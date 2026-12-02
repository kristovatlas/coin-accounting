"""Transfers in the lot engine (ADR 0009, ADR 0043, #238): a late choice after the replay stopped, a
refused link's fee basis on a gift, a created lot's status, the fee's lots besides a named choice, and
money figured in the engine's own context whatever the caller's (T-502). Hand-worked figures."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal, localcontext

from coinacct.tax.engine import (
    Acquisition,
    Coin,
    Disposal,
    Event,
    LateIdentification,
    Lot,
    Moved,
    OpeningAllocation,
    OpeningLot,
    Pick,
    Transfer,
    Untraced,
    Wallet,
    run,
)

D = Decimal
DAY = date(2025, 3, 1)
AT = datetime(2025, 3, 1, 12, tzinfo=UTC)
ONTIME = datetime(2025, 3, 1, 11, tzinfo=UTC)
LATE = datetime(2026, 1, 1, 12, tzinfo=UTC)


def noon(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 12, tzinfo=UTC)


def buy(id: str, day: date, sats: int, basis: str, account: str = "x") -> Acquisition:
    return Acquisition(id, account, day, "buy", sats, D(basis))


def test_a_late_transfer_after_the_replay_stopped_is_marked_not_replayed() -> None:
    # The two runs part at wd2 (the real run creates a lot for x's unrecorded sats, the replay, where x
    # holds recorded lots, refuses the basis named for them): a late transfer after that is judged on
    # the user's lots, and its warning says so (Result.replay_stopped, #238)
    created = Transfer(
        "wd0", "e", "w", date(2025, 2, 1), noon(date(2025, 2, 1)), "withdrawal", 10,
        missing_basis=D("2.00"), missing_acquired=date(2024, 6, 1),
    )  # fmt: skip
    hop = Transfer(
        "t1", "w", "x", date(2025, 3, 1), noon(date(2025, 3, 1)), "deposit", 10,
        picks=(Pick("wd0@@unrecorded@wd0", 10),), identified_at=LATE,
    )  # fmt: skip
    empty = Disposal("s1", "x", date(2025, 3, 2), noon(date(2025, 3, 2)), "sell", 10, D("50.00"))
    wd2 = Transfer(
        "wd2", "x", "y", date(2025, 3, 3), noon(date(2025, 3, 3)), "withdrawal", 10,
        missing_basis=D("3.00"), missing_acquired=date(2024, 7, 1),
    )  # fmt: skip
    on = date(2025, 3, 4)
    late = Transfer("t9", "w", "z", on, noon(on), "deposit", 10, picks=(Pick("b9", 10),), identified_at=LATE)
    b1, b9 = buy("b1", date(2024, 1, 1), 10, "1.00", "w"), buy("b9", on, 10, "9.00", "w")
    events: list[Event] = [b1, created, hop, empty, wd2, b9, late]
    result = run(events)
    assert result.replay_stopped == "wd2"
    assert result.late[-1] == LateIdentification(
        "t9", LATE, (Moved("t9", "b1", "b1@t9", "z", 10, D("1.00"), date(2024, 1, 1)),), replayed=False
    )


def test_a_refused_link_leaves_a_gifts_fee_basis_on_both_its_bases() -> None:
    # A gift (donor basis $100, FMV $60 at the gift) withdrawn into a coin-traced wallet, with links over
    # the 990,000 sats that arrived: the links block and are left out, and the fee's 10,000 sats pass
    # their shares of both bases ($1.00 and $0.60) to the moved part, which so keeps the whole lot's
    # $100.00 and $60.00 (ADR 0043)
    gift = Acquisition(
        "G", "x", date(2024, 6, 1), "gift_in", 1_000_000, D("100.00"), D("60.00"), date(2020, 1, 1)
    )
    wd = Transfer(
        "wd", "x", "w", DAY, AT, "withdrawal", 1_000_000, fee_sats=10_000,
        coins=(Coin("c1:0", 1_000_000, 1_000_000),),
    )  # fmt: skip
    result = run([gift, wd], wallets={"w": Wallet(datetime(2025, 1, 1, tzinfo=UTC))})
    assert result.blocking == (
        Untraced("wd", "bad_link", "its links hold 1000000 sats, more than the 990000 that arrived"),
    )
    assert result.holdings == (
        Lot("G@wd", "w", date(2020, 1, 1), 990_000, D("100.00"), False, D("60.00"), date(2024, 6, 1)),
    )
    assert result.coins == ()


CREATED = Transfer(
    "wd", "e", "y", date(2024, 7, 1), noon(date(2024, 7, 1)), "withdrawal", 1_000,
    missing_basis=D("2.00"), missing_acquired=date(2024, 6, 1),
)  # fmt: skip


def test_a_lot_created_for_unrecorded_sats_is_sold_at_its_cost_not_as_a_gift() -> None:
    on = date(2024, 8, 1)
    sale = Disposal("s", "y", on, noon(on), "sell", 1_000, D("5.00"))
    result = run([CREATED, sale])
    assert [(a.lot, a.basis, a.rule, a.acquired) for a in result.allocations] == [
        ("wd@@unrecorded@wd", D("2.00"), "cost", date(2024, 6, 1))
    ]


def test_an_opening_allocation_matching_a_created_lot_differs_from_nothing() -> None:
    # the allocation names the created lot's sats, basis and date, and it was no gift: no warning
    allocation = OpeningAllocation(
        "open", "y", date(2025, 1, 1), (OpeningLot(1_000, D("2.00"), date(2024, 6, 1)),),
        datetime(2024, 12, 20, tzinfo=UTC), "the actual unit method",
    )  # fmt: skip
    result = run([CREATED, allocation])
    assert result.opening_differs == ()
    assert [lot.id for lot in result.replaced] == ["wd@@unrecorded@wd"]


def test_a_named_choice_s_fee_takes_a_whole_older_lot() -> None:
    # The user names B's 50,000 sats to arrive; the 10,000-sat fee takes FIFO's next sats besides them:
    # all of A, whose $1.00 then passes to the moved part (ADR 0043)
    events: list[Event] = [
        buy("A", date(2024, 1, 1), 10_000, "1.00"),
        buy("B", date(2024, 2, 1), 50_000, "5.00"),
        Transfer(
            "wd", "x", "y", DAY, AT, "withdrawal", 60_000, fee_sats=10_000,
            picks=(Pick("B", 50_000),), identified_at=ONTIME,
        ),
    ]  # fmt: skip
    result = run(events)
    assert result.moves == (
        Moved("wd", "B", "B@wd", "y", 50_000, D("6.00"), date(2024, 2, 1), 10_000, ("A",)),
    )
    assert result.late == () and result.blocking == ()


def test_a_named_choice_s_fee_skips_a_lot_already_used_up() -> None:
    # A was sold first; the fee besides C's named sats takes 10,000 of B, never a part of the empty A
    events: list[Event] = [
        buy("A", date(2024, 1, 1), 10_000, "1.00"),
        buy("B", date(2024, 2, 1), 50_000, "5.00"),
        buy("C", date(2024, 3, 1), 50_000, "7.00"),
        Disposal("s0", "x", DAY, datetime(2025, 3, 1, 10, tzinfo=UTC), "sell", 10_000, D("3.00")),
        Transfer(
            "wd", "x", "y", DAY, AT, "withdrawal", 60_000, fee_sats=10_000,
            picks=(Pick("C", 50_000),), identified_at=ONTIME,
        ),
    ]  # fmt: skip
    result = run(events)
    assert result.moves == (
        Moved("wd", "C", "C@wd", "y", 50_000, D("8.00"), date(2024, 3, 1), 10_000, ("B",)),
    )
    assert [(lot.id, lot.sats, lot.basis) for lot in result.holdings] == [
        ("B", 40_000, D("4.00")),
        ("C@wd", 50_000, D("8.00")),
    ]
    assert result.late == () and result.blocking == ()


def test_a_callers_lowered_precision_cant_round_a_carried_fee_basis() -> None:
    # T-502: the engine figures in the fixed money context. B (10,000 sats, $1,234.56) all goes to the
    # fee and its basis joins A's moved part: $2,234.56 exactly, even where the caller's context keeps
    # only four digits
    events: list[Event] = [
        buy("A", date(2024, 1, 1), 90_000, "1000.00"),
        buy("B", date(2024, 2, 1), 10_000, "1234.56"),
        Transfer("wd", "x", "y", DAY, AT, "withdrawal", 100_000, fee_sats=10_000),
    ]
    with localcontext() as ctx:
        ctx.prec = 4
        result = run(events)
    assert result.moves == (
        Moved("wd", "A", "A@wd", "y", 90_000, D("2234.56"), date(2024, 1, 1), 10_000, ("B",)),
    )
