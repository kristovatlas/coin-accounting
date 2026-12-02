"""A gift received keeps what makes it one when part of it moves (IRC §1015(a); ADR 0009): the loss
basis of what stays behind, and the donor's basis of what moved. Hand-worked figures."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from coinacct.tax.engine import Acquisition, Disposal, Transfer, run

D = Decimal


def at(on: date) -> datetime:
    return datetime(on.year, on.month, on.day, 12, tzinfo=UTC)


def gift(fmv: str) -> Acquisition:
    return Acquisition(
        "G", "x", date(2024, 1, 1), "gift_in", 1_000, D("10.00"), fmv=D(fmv), donor_acquired=date(2020, 1, 1)
    )


def test_the_part_of_a_gift_left_behind_by_a_transfer_keeps_its_loss_basis() -> None:
    # $10.00 donor basis, $6.00 FMV at the gift: 400 sats move ($4.00, loss $2.40), and the 600 left
    # keep $6.00 and their loss basis of $3.60.
    on = date(2024, 2, 1)
    move = Transfer("t", "x", "y", on, at(on), "withdrawal", 400)
    result = run([gift("6.00"), move])
    held = {lot.id: (lot.sats, lot.basis, lot.loss_basis) for lot in result.holdings}
    assert held == {"G": (600, D("6.00"), D("3.60")), "G@t": (400, D("4.00"), D("2.40"))}


def test_a_moved_gift_is_sold_on_the_donors_basis() -> None:
    # FMV above the donor's basis: no loss basis, but the moved lot is still a gift ("donor")
    move = Transfer("t", "x", "y", date(2024, 2, 1), at(date(2024, 2, 1)), "withdrawal", 1_000)
    sale = Disposal("s", "y", date(2024, 3, 1), at(date(2024, 3, 1)), "sell", 1_000, D("20.00"))
    result = run([gift("12.00"), move, sale])
    assert [(a.lot, a.basis, a.rule) for a in result.allocations] == [("G@t", D("10.00"), "donor")]
