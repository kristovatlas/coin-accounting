"""Late choices of a transfer's lots (ADR 0008 §4, ADR 0021 §2, ADR 0043; #238; T-508): the standing
method's figures a warning shows, and the replay following an on-time choice of the arriving sats.
Hand-worked figures."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from coinacct.tax.engine import Acquisition, Disposal, Event, Moved, Pick, Transfer, run

D = Decimal
DAY = date(2025, 1, 1)


def at(day: date, hour: int = 12) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


def test_a_late_transfers_warning_passes_an_all_fee_gifts_lower_basis_to_the_oldest_part_adr0043() -> None:
    # FIFO would move a's 1,000 and give the gift's 100 (donor $5, FMV $2) all to the fee: its lower
    # basis, $2, joins a's moved part in the warning: $12. The user chose b and a, late.
    events: list[Event] = [
        Acquisition("a", "x", date(2024, 1, 1), "buy", 1_000, D("10.00")),
        Acquisition("g", "x", date(2024, 2, 1), "gift_in", 100, D("5.00"), D("2.00"), date(2020, 1, 1)),
        Acquisition("b", "x", date(2024, 3, 1), "buy", 1_000, D("30.00")),
        Transfer(
            "wd",
            "x",
            "w",
            DAY,
            at(DAY),
            "withdrawal",
            1_100,
            100,
            picks=(Pick("b", 1_000), Pick("a", 100)),
            identified_at=at(DAY, 18),
        ),
    ]
    (late,) = run(events).late
    assert late.standing == (Moved("wd", "a", "a@wd", "w", 1_000, D("12.00"), date(2024, 1, 1), 100, ("g",)),)


def test_the_replay_follows_an_on_time_choice_of_the_arriving_sats_so_a_later_matching_choice_isnt_late() -> (
    None
):
    # The user names e2's 8 sats to arrive, on time; the fee takes e1's 2 (ADR 0043). The replay moves the
    # same: e2@wd arrives in w. A later sale choosing e2@wd, late, is what FIFO would sell there too.
    sold = date(2025, 2, 1)
    events: list[Event] = [
        Acquisition("e1", "x", date(2024, 1, 1), "buy", 10, D("1.00")),
        Acquisition("e2", "x", date(2024, 2, 1), "buy", 10, D("3.00")),
        Transfer(
            "wd",
            "x",
            "w",
            DAY,
            at(DAY),
            "withdrawal",
            10,
            2,
            picks=(Pick("e2", 8),),
            identified_at=at(DAY, 9),
        ),
        Disposal(
            "s",
            "w",
            sold,
            at(sold),
            "sell",
            8,
            D("5.00"),
            (Pick("e2@wd", 8),),
            datetime(2025, 6, 1, tzinfo=UTC),
        ),
    ]
    result = run(events)
    assert result.replay_stopped is None
    assert result.late == ()
    assert [(a.lot, a.basis) for a in result.allocations] == [("e2@wd", D("2.60"))]
