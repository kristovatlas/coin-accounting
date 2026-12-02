"""The 2025 opening allocation's lots and placeholder, its warnings' order, and which accounts count as
holding recorded lots afterwards (ADR 0008 §6, ADR 0009, ADR 0041 §5, T-509): hand-worked figures."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from coinacct.tax.engine import (
    ZERO,
    Acquisition,
    Disposal,
    Event,
    Lot,
    MissingLots,
    OpeningAllocation,
    OpeningLot,
    Transfer,
    UnknownBasis,
    Wallet,
    run,
)

D = Decimal
DAY = date(2025, 1, 1)
RECORDED = datetime(2024, 12, 20, tzinfo=UTC)

# x held two lots before 2025: 600 sats from 2023 ($6) and 400 from 2024 ($8)
HELD: list[Event] = [
    Acquisition("a", "x", date(2023, 5, 1), "buy", 600, D("6.00")),
    Acquisition("b", "x", date(2024, 5, 1), "buy", 400, D("8.00")),
]


def opening(*lots: OpeningLot, **kw: Any) -> OpeningAllocation:
    return OpeningAllocation(
        kw.pop("id", "open"),
        kw.pop("account", "x"),
        DAY,
        lots,
        RECORDED,
        "the actual unit method, by the wallet's records",
    )


def at(on: date, hour: int = 12) -> datetime:
    return datetime(on.year, on.month, on.day, hour, tzinfo=UTC)


def sell(id: str, account: str, on: date, sats: int, proceeds: str) -> Disposal:
    return Disposal(id, account, on, at(on), "sell", sats, D(proceeds))


def withdraw(id: str, account: str, to: str, on: date, sats: int) -> Transfer:
    return Transfer(id, account, to, on, at(on), "withdrawal", sats)


def test_a_coin_traced_wallets_allocation_with_no_coins_stays_in_the_pool() -> None:
    """Nothing is on a coin: the whole pool is replaced, and the allocated lots stay in it (ADR 0041 §5)."""
    wallet = Acquisition("w1", "w", date(2024, 1, 1), "buy", 50, D("1.00"))
    result = run(
        [wallet, opening(OpeningLot(50, D("1.00"), date(2024, 1, 1)), account="w")],
        wallets={"w": Wallet(datetime(2024, 1, 1, tzinfo=UTC))},
    )
    assert result.blocking == ()
    assert [(lot.id, lot.sats) for lot in result.replaced] == [("w1", 50)]
    assert [(p.lot, p.sats) for p in result.pool] == [("open@1", 50)]


def test_only_lots_still_holding_sats_are_replaced_a_single_sat_included() -> None:
    # `a` is sold in full before 2025: nothing of it is left to replace. `c` holds a single sat: it is
    # replaced like any other lot, so it is no longer held.
    events: list[Event] = [
        *HELD,
        Acquisition("c", "x", date(2024, 6, 1), "buy", 1, D("0.01")),
        sell("s", "x", date(2024, 7, 1), 600, "9.00"),
        opening(OpeningLot(401, D("8.01"), date(2024, 5, 1))),
    ]
    result = run(events)
    assert [(lot.id, lot.sats) for lot in result.replaced] == [("b", 400), ("c", 1)]
    assert [(lot.id, lot.sats) for lot in result.holdings] == [("open@1", 401)]


def test_an_allocated_gift_keeps_the_donor_rule_and_a_plain_lot_the_cost_rule() -> None:
    # A lot with a gift date (`received`) is a gift's unused basis: its gain basis is the donor's
    # ("donor"), even without a loss basis; a lot without one is the user's own cost.
    allocation = opening(
        OpeningLot(400, D("4.00"), date(2021, 1, 1)),
        OpeningLot(600, D("10.00"), date(2020, 1, 1), received=date(2022, 1, 1)),
    )
    result = run([*HELD, allocation, sell("s", "x", date(2026, 3, 1), 1_000, "30.00")])
    assert [(a.lot, a.sats, a.basis, a.rule) for a in result.allocations] == [
        ("open@1", 400, D("4.00"), "cost"),
        ("open@2", 600, D("10.00"), "donor"),
    ]


def test_the_shortfall_placeholder_is_the_accounts_own_lot_of_unknown_basis_t509() -> None:
    result = run([*HELD, opening(OpeningLot(900, D("12.00"), date(2023, 1, 1)))])
    placeholder = Lot("open@@placeholder", "x", DAY, 100, ZERO, False, None, None, True)
    assert result.placeholders == (placeholder,)
    assert [lot for lot in result.holdings if lot.id == "open@@placeholder"] == [placeholder]
    assert UnknownBasis("open@@placeholder") in result.blocking


def test_a_sale_of_every_held_sat_uses_the_placeholder_too() -> None:
    allocation = opening(OpeningLot(900, D("12.00"), date(2023, 1, 1)))
    result = run([*HELD, allocation, sell("s", "x", date(2025, 3, 1), 1_000, "50.00")])
    assert [(a.lot, a.sats, a.basis, a.rule) for a in result.allocations] == [
        ("open@1", 900, D("12.00"), "cost"),
        ("open@@placeholder", 100, ZERO, "unknown"),
    ]
    assert not any(isinstance(b, MissingLots) for b in result.blocking)


def test_the_placeholder_moved_on_is_still_not_a_lot_the_user_recorded_adr0009() -> None:
    # The placeholder (100 sats) moves to y and on to q; y never held a lot the user recorded, so a
    # withdrawal from it with nothing left creates a lot for its sats (ADR 0009), of unknown basis.
    events: list[Event] = [
        *HELD,
        opening(OpeningLot(900, D("12.00"), date(2023, 1, 1))),
        sell("s", "x", date(2025, 2, 1), 900, "50.00"),
        withdraw("t1", "x", "y", date(2025, 3, 1), 100),
        withdraw("t2", "y", "q", date(2025, 4, 1), 100),
        withdraw("t3", "y", "q", date(2025, 5, 1), 50),
    ]
    result = run(events)
    assert [(lot.id, lot.account, lot.sats, lot.unknown_basis) for lot in result.created] == [
        ("t3@@unrecorded", "y", 50, True)
    ]
    assert not any(isinstance(b, MissingLots) for b in result.blocking)


def test_an_allocation_makes_its_account_one_holding_recorded_lots() -> None:
    # x holds only a lot created for an unrecorded withdrawal (ADR 0009) until its allocation: the
    # allocated lots are the user's own record, so a later withdrawal from x with nothing left is
    # missing basis, not a new lot.
    events: list[Event] = [
        withdraw("t", "z", "x", date(2024, 3, 1), 1_000),
        opening(OpeningLot(1_000, D("20.00"), date(2023, 1, 1))),
        sell("s", "x", date(2025, 2, 1), 1_000, "50.00"),
        withdraw("w2", "x", "y", date(2025, 3, 1), 100),
    ]
    result = run(events)
    assert [lot.id for lot in result.created] == ["t@@unrecorded"]
    assert MissingLots("w2", 100, ZERO) in result.blocking


def test_opening_differs_lists_groups_by_date_then_inheritance_gift_date_and_fifo_place() -> None:
    # Groups of the same acquisition date (2022-01-01): a gift without a loss basis comes before one
    # with (no gift date sorts first), and among those, the earlier FIFO place first, whatever order
    # the user allocated them in. An inherited lot of an earlier date comes before a later plain one.
    allocation = opening(
        OpeningLot(100, D("1.00"), date(2021, 1, 1)),
        OpeningLot(100, D("1.00"), date(2020, 1, 1), always_long=True),
        OpeningLot(100, D("1.00"), date(2022, 1, 1), received=date(2022, 6, 1)),
        OpeningLot(100, D("1.00"), date(2022, 1, 1), loss_basis=D("0.50"), received=date(2022, 3, 1)),
        OpeningLot(100, D("1.00"), date(2022, 1, 1), received=date(2022, 4, 1)),
    )
    result = run([*HELD, allocation])
    assert [(d.acquired, d.always_long, d.loss_from, d.fifo, d.gift) for d in result.opening_differs] == [
        (date(2020, 1, 1), True, None, date(2020, 1, 1), False),
        (date(2021, 1, 1), False, None, date(2021, 1, 1), False),
        (date(2022, 1, 1), False, None, date(2022, 4, 1), True),
        (date(2022, 1, 1), False, None, date(2022, 6, 1), True),
        (date(2022, 1, 1), False, date(2022, 3, 1), date(2022, 3, 1), True),
        (date(2023, 5, 1), False, None, date(2023, 5, 1), False),
        (date(2024, 5, 1), False, None, date(2024, 5, 1), False),
    ]
