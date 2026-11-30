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
  queue holds it (`Reorged`). Not yet passed: unconfirmed transactions only the mempool holds, which
  no event or link names in the chain cache (#293). A blocking condition of any year blocks every
  report (`Blocked`).
- **Stale choices** (ADR 0044, #323): every report, blocked or not, lists each event whose stored
  choice of lots the engine couldn't apply (`Stale`), with the warning that the user's identification
  wasn't used and the method that was: the account's FIFO standing order, or FIFO otherwise (the
  ledger passes no other method).
- **Holdings** as of a date are the lots the engine's run up to that date left (`ledger.run_upto`),
  blocked by anything that blocks the whole run, and without a price (no value or unrealized gain).
- **Income** rows name no source yet.
- **The audit trail** (`audit_trail`) is the tax year's events with the lot movements the engine
  recorded for each, and the events whose choice went stale marked as taking FIFO, with the choice
  dropped (ADR 0044); those whose stored choice automatic mode didn't use (ADR 0021 §1); whether FIFO
  was the account's standing order; and each stored event's txid (T-503). It is blocked as every
  report is.

An engine refusal, of the run or of a builder, is the fixed message `ledger.refused` gives (T-403).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Final, Literal

from coinacct.services.imports import ImportRefused
from coinacct.services.ledger import Ledger, Run, named, refused, run_upto, standing_methods
from coinacct.storage.events import Choice
from coinacct.tax import engine
from coinacct.tax import reports as builders
from coinacct.tax.engine import Acquisition, Disposal, Event, LateIdentification, Pick, Transfer, WalletTx
from coinacct.tax.reports import (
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
from coinacct.tax.rules import FIRST_YEAR, LAST_YEAR, y2024

# the builders' result types are re-exported for the API, which imports only services (architecture §2)
__all__ = [
    "FIRST_YEAR",
    "LAST_YEAR",
    "YEAR_REFUSED",
    "Acquisition",
    "AuditTrail",
    "Blocked",
    "Disposal",
    "Form8949",
    "Holdings",
    "IncomeSummary",
    "LateIdentification",
    "Movement",
    "Reorged",
    "Report",
    "Reports",
    "Row",
    "Sale",
    "Stale",
    "Term",
    "Total",
    "Transfer",
    "WalletTx",
    "YearSummary",
    "sales",
]

YEAR_REFUSED: Final = f"a tax year is a whole number from {FIRST_YEAR} to {LAST_YEAR}"
_WARNING: Final = (
    "your choice of lots for this event couldn't be applied, so it wasn't used: {} was used instead"
)


@dataclass(frozen=True, slots=True)
class Reorged:
    """Blocking: a stored event built on a transaction a reorg removed, still in the review queue."""

    event: int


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


@dataclass(frozen=True, slots=True)
class Report[T]:
    """A report, or why it can't be built, with every stale choice's warning and automatic mode's
    unused choices (ADR 0021 §1)."""

    report: T | Blocked
    stale: tuple[Stale, ...]
    automatic: tuple[int, ...]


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

    def __init__(self, ledger: Ledger) -> None:
        self._ledger = ledger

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

    def _report[T](self, build: Callable[[Run, list[object]], T | Blocked]) -> Report[T]:
        run = self._ledger.run()
        blocking: list[object] = [*run.unchecked, *(Reorged(i) for i in run.reorged)]
        try:
            built = build(run, blocking)
        except engine.EngineError as e:
            raise refused(e) from None
        return Report(built, _stale(run), run.automatic)
