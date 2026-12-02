"""The 2025 opening allocation's deadline (ADR 0041 §5, Rev. Proc. 2024-28 §5.02(4), T-508): the user's
first sale, disposition or transfer on or after 2025-01-01, by its recorded time, or the 2025 return's
due date if that is earlier. Synthetic figures."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from coinacct.tax.engine import (
    RETURN_DUE_2025,
    Acquisition,
    Disposal,
    Event,
    LateOpening,
    OpeningAllocation,
    OpeningLot,
    run,
)

D = Decimal
HELD: list[Event] = [Acquisition("a", "x", date(2023, 5, 1), "buy", 1_000, D("10.00"))]


def opening(sats: int, recorded_at: datetime) -> OpeningAllocation:
    lots = (OpeningLot(sats, D("10.00"), date(2023, 5, 1)),)
    return OpeningAllocation("open", "x", date(2025, 1, 1), lots, recorded_at, "the actual unit method")


def sell(id: str, at: datetime) -> Disposal:
    return Disposal(id, "x", at.date(), at, "sell", 100, D("5.00"))


def test_the_deadline_is_the_first_2025_sale_not_a_2024_one_or_a_later_one() -> None:
    # recorded after the first 2025 sale and before the second: late, against the first. The 2024 sale
    # doesn't count
    recorded = datetime(2025, 3, 1, 18, tzinfo=UTC)
    first = datetime(2025, 3, 1, 12, tzinfo=UTC)
    events = [
        *HELD,
        sell("s0", datetime(2024, 6, 1, 12, tzinfo=UTC)),
        opening(900, recorded),
        sell("s1", first),
        sell("s2", datetime(2025, 3, 2, 12, tzinfo=UTC)),
    ]
    assert run(events).opening_late == (LateOpening("open", recorded, first, "s1"),)


def test_a_sale_on_the_opening_day_itself_is_the_deadline() -> None:
    sale = datetime(2025, 1, 1, 12, tzinfo=UTC)
    recorded = datetime(2025, 1, 1, 13, tzinfo=UTC)
    events = [*HELD, opening(1_000, recorded), sell("s", sale)]
    assert run(events).opening_late == (LateOpening("open", recorded, sale, "s"),)


def test_of_two_sales_at_one_moment_the_first_in_run_order_is_named() -> None:
    sale = datetime(2025, 3, 1, 12, tzinfo=UTC)
    recorded = datetime(2025, 4, 1, tzinfo=UTC)
    events = [*HELD, opening(1_000, recorded), sell("s1", sale), sell("s2", sale)]
    assert run(events).opening_late == (LateOpening("open", recorded, sale, "s1"),)


def test_a_first_sale_at_the_due_moment_leaves_the_due_date_as_the_deadline() -> None:
    # the sale isn't before the due date, so the due date is the deadline, naming no event
    recorded = datetime(2026, 5, 1, tzinfo=UTC)
    events = [*HELD, opening(1_000, recorded), sell("s", RETURN_DUE_2025)]
    assert run(events).opening_late == (LateOpening("open", recorded, RETURN_DUE_2025, None),)
