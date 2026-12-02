"""Chain events in chain order, at ordering moments, with their raw times (ADR 0046 §1, §2; T-501,
T-508): the engine checks the caller's order and judges lateness and the opening deadline by the
recorded times. Hand-worked figures."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from coinacct.tax.engine import (
    Acquisition,
    ChainPlace,
    Coin,
    CoinLot,
    Disposal,
    EngineError,
    Event,
    LateOpening,
    OpeningLot,
    Pick,
    Received,
    Spent,
    Transfer,
    Untraced,
    Wallet,
    WalletTx,
    run,
)
from coinacct.tax.tracing import Output
from tests.unit.tax.test_engine_opening import HELD, opening
from tests.unit.tax.test_engine_wallets import BTC, COIN, DAY, PAY, WALLETS, change

D = Decimal
NOON = datetime(2025, 3, 1, 12, tzinfo=UTC)
FEE = 10_000


def spend(id: str, at: datetime, **kw: Any) -> Disposal:
    return Disposal(id, "w", DAY, at, "spend", BTC // 2, D("50000.00"), **kw)


def placed(leaving: Disposal, at: datetime, place: ChainPlace | None) -> WalletTx:
    """The wallet's coin c0:0 spent in t1: half pays `leaving`, the rest is change, less the fee."""
    outs = (Output(0, BTC // 2, PAY, event=leaving.id), change(1, BTC // 2 - FEE))
    return WalletTx("txt1", "w", DAY, at, "t1", (Spent("c0:0", BTC, "w"),), outs, leaving, (), place)


def received(id: str, at: datetime, place: ChainPlace | None, rank: int = 0) -> Received:
    return Received(id, "w", DAY, at, f"{id}:0", 1_000, place, rank)


def test_chain_events_in_chain_order_run_at_their_ordering_moments() -> None:
    """The second block's time is earlier than the first's: the caller gives it the first's moment, and
    its place says it comes second (ADR 0046 §1)."""
    first = placed(spend("s", NOON), NOON, ChainPlace(100, 3, NOON))
    later = NOON - timedelta(minutes=30)  # the next block, dated earlier
    second = received("r", NOON, ChainPlace(101, 1, later))
    result = run([*COIN, first, second], wallets=WALLETS)
    # it ran: received after the tracking start with no link, it blocks as an unrecorded receipt
    assert [(b.event, b.reason) for b in result.blocking if isinstance(b, Untraced)] == [
        ("r", "unrecorded_receipt")
    ]


@pytest.mark.parametrize(
    "second",
    [ChainPlace(100, 2, NOON), ChainPlace(99, 9, NOON)],
    ids=["earlier-position", "earlier-block"],
)
def test_a_chain_event_out_of_chain_order_is_refused(second: ChainPlace) -> None:
    first = placed(spend("s", NOON), NOON, ChainPlace(100, 3, NOON))
    with pytest.raises(EngineError, match="out of chain order"):
        run([*COIN, first, received("r", NOON, second)], wallets=WALLETS)


def test_a_moment_before_its_block_time_is_refused() -> None:
    with pytest.raises(EngineError, match="before its block time"):
        run(
            [*COIN, placed(spend("s", NOON), NOON, ChainPlace(100, 3, NOON + timedelta(seconds=1)))],
            wallets=WALLETS,
        )


def test_every_chain_event_carries_its_place_or_none_does() -> None:
    first = placed(spend("s", NOON), NOON, ChainPlace(100, 3, NOON))
    with pytest.raises(EngineError, match="or none does"):
        run([*COIN, first, received("r", NOON, None)], wallets=WALLETS)
    unplaced = placed(spend("s", NOON), NOON, None)
    with pytest.raises(EngineError, match="or none does"):
        run(
            [*COIN, unplaced, received("r", NOON, ChainPlace(101, 1, NOON))],
            wallets=WALLETS,
        )


@pytest.mark.parametrize(
    ("place", "match"),
    [
        (ChainPlace(-1, 0, NOON), "height"),
        (ChainPlace(True, 0, NOON), "height"),
        (ChainPlace(100, -1, NOON), "position"),
        (ChainPlace(100, 1.0, NOON), "position"),  # type: ignore[arg-type]
        (ChainPlace(100, 1, NOON.replace(tzinfo=None)), "block time"),
        (ChainPlace(100, 1, NOON.astimezone(timezone(timedelta(hours=1)))), "block time"),
        ((100, 1, NOON), "ChainPlace"),
        (ChainPlace(100, 1, NOON, NOON.replace(tzinfo=None)), "block time override"),
        (ChainPlace(100, 1, NOON, NOON - timedelta(hours=2, seconds=1)), "more than two hours off"),
        (ChainPlace(100, 1, NOON, NOON + timedelta(hours=2, seconds=1)), "more than two hours off"),
    ],
)
def test_a_malformed_place_is_refused(place: Any, match: str) -> None:
    with pytest.raises(EngineError, match=match):
        run([*COIN, placed(spend("s", NOON), NOON, place)], wallets=WALLETS)


def test_coins_one_transaction_pays_come_in_their_canonical_rank_after_its_wallet_transaction() -> None:
    place = ChainPlace(100, 3, NOON)
    wallet_tx = placed(spend("s", NOON), NOON, place)
    ok = run(
        [*COIN, wallet_tx, received("r0", NOON, place, 0), received("r1", NOON, place, 1)], wallets=WALLETS
    )
    assert [b.event for b in ok.blocking if isinstance(b, Untraced)] == ["r0", "r1"]  # both ran
    with pytest.raises(EngineError, match="out of chain order"):
        run([*COIN, received("r1", NOON, place, 1), received("r0", NOON, place, 0)], wallets=WALLETS)
    with pytest.raises(EngineError, match="out of chain order"):
        run([*COIN, received("r0", NOON, place, 0), wallet_tx], wallets=WALLETS)
    with pytest.raises(EngineError, match="out of chain order"):  # two at one place and rank
        run([*COIN, received("r0", NOON, place, 0), received("r1", NOON, place, 0)], wallets=WALLETS)
    for rank in (-1, True):
        with pytest.raises(EngineError, match="rank"):
            run([*COIN, received("r0", NOON, place, rank)], wallets=WALLETS)


# The engine's own crossing check (ADR 0046 §1's defence in depth): an off-chain event of an account a
# chain event touches, recorded after the chain event's block time but run before it.


@pytest.mark.parametrize("minutes", [10, 0], ids=["after-its-block-time", "at-its-block-time"])
def test_a_chain_event_run_after_an_off_chain_event_recorded_after_its_block_blocks(minutes: int) -> None:
    """Recorded at or after the chain event's block time, the off-chain event should come after it (at an
    equal moment the chain event is first), yet it ran before."""
    withdrawal = Transfer("x", "ex", "w", DAY, NOON + timedelta(minutes=minutes), "withdrawal", 1_000)
    moved = placed(
        spend("s", NOON + timedelta(minutes=20)), NOON + timedelta(minutes=20), ChainPlace(100, 3, NOON)
    )
    result = run(
        [Acquisition("e", "ex", date(2024, 1, 1), "buy", 1_000, D("1.00")), *COIN, withdrawal, moved],
        wallets=WALLETS,
    )
    assert [(b.event, b.reason) for b in result.blocking if isinstance(b, Untraced)] == [
        ("txt1", "chain_order")
    ]


@pytest.mark.parametrize(
    ("account", "minutes"),
    [("w", -1), ("other", 10)],
    ids=["recorded-before-the-block-time", "another-account"],
)
def test_an_off_chain_event_before_the_block_time_or_of_another_account_doesnt_block(
    account: str, minutes: int
) -> None:
    sale = Transfer("o", "ex", account, DAY, NOON + timedelta(minutes=minutes), "withdrawal", 1_000)
    held = Acquisition("h", "ex", date(2024, 1, 1), "buy", 1_000, D("1.00"))
    moved = placed(
        spend("s", NOON + timedelta(minutes=20)), NOON + timedelta(minutes=20), ChainPlace(100, 3, NOON)
    )
    result = run([held, *COIN, sale, moved], wallets=WALLETS)
    assert [b for b in result.blocking if isinstance(b, Untraced) and b.reason == "chain_order"] == []


# Raw times (ADR 0046 §2): a late choice is judged against the recorded time, never the ordering moment.

LOTS: list[Event] = [
    Acquisition("a", "x", date(2024, 1, 1), "buy", 600, D("6.00")),
    Acquisition("b", "x", date(2024, 2, 1), "buy", 400, D("8.00")),
]


def sell(**kw: Any) -> Disposal:
    return Disposal("s", "x", DAY, NOON, "sell", 400, D("10.00"), (Pick("b", 400),), **kw)


def test_a_choice_after_the_recorded_time_is_late_though_before_the_moment_t508() -> None:
    chosen = NOON - timedelta(minutes=5)
    on_time = run([*LOTS, sell(identified_at=chosen)])
    assert on_time.late == ()
    late = run([*LOTS, sell(identified_at=chosen, raw_at=NOON - timedelta(minutes=10))])
    assert [w.disposal for w in late.late] == ["s"]
    assert run([*LOTS, sell(identified_at=chosen, raw_at=chosen)]).late == ()  # at the recorded time: on time


def test_the_replay_judges_by_the_recorded_time_too_t508() -> None:
    """A choice late by the recorded time is disregarded in the replay: the next late choice is judged
    against the standing method's lots, not the user's (ADR 0040)."""
    first = sell(identified_at=NOON - timedelta(minutes=5), raw_at=NOON - timedelta(minutes=10))
    again = Disposal(
        "t",
        "x",
        DAY,
        NOON + timedelta(hours=1),
        "sell",
        600,
        D("10.00"),
        (Pick("a", 600),),
        NOON + timedelta(hours=2),
    )
    late = run([*LOTS, first, again]).late
    assert [w.disposal for w in late] == ["s", "t"]
    assert [(p.lot, p.sats) for p in late[1].standing] == [("a", 200), ("b", 400)]  # it sold a's 400 first
    # on time by its recorded time, the first choice is followed in the replay, and the second matches it
    assert run([*LOTS, replace(first, raw_at=None), again]).late == ()


@pytest.mark.parametrize(
    ("raw_at", "match"),
    [
        (NOON + timedelta(seconds=1), "after its moment"),
        (NOON.replace(tzinfo=None), "recorded time must be"),
    ],
)
def test_a_recorded_time_after_the_moment_or_not_utc_is_refused(raw_at: datetime, match: str) -> None:
    with pytest.raises(EngineError, match=match):
        run([*LOTS, sell(identified_at=NOON, raw_at=raw_at)])
    leaving = spend("s", NOON, raw_at=raw_at)
    with pytest.raises(EngineError, match=match):  # a wallet transaction's leaving event is checked too
        run([*COIN, placed(leaving, NOON, ChainPlace(100, 3, NOON))], wallets=WALLETS)


def test_the_opening_deadline_is_the_earliest_recorded_time_not_the_first_in_run_order_t508() -> None:
    """The second sale ran after the first but was recorded before it (its block time, say): the
    allocation must come before that (ADR 0046 §2, Rev. Proc. 2024-28 §5.02(4))."""
    first = Disposal("s1", "x", date(2025, 3, 1), NOON, "sell", 10, D("1.00"))
    second = Disposal(
        "s2",
        "x",
        date(2025, 3, 1),
        NOON + timedelta(hours=1),
        "sell",
        10,
        D("1.00"),
        raw_at=NOON - timedelta(hours=1),
    )
    recorded_at = NOON - timedelta(minutes=30)
    allocation = opening(OpeningLot(1_000, D("12.00"), date(2023, 1, 1)), recorded_at=recorded_at)
    assert run([*HELD, allocation, first]).opening_late == ()
    result = run([*HELD, allocation, first, second])
    assert result.opening_late == (LateOpening("open", recorded_at, NOON - timedelta(hours=1), "s2"),)


def test_a_wallet_transactions_block_time_is_its_raw_time_for_the_opening_deadline() -> None:
    later = NOON + timedelta(hours=2)
    allocation = opening(
        OpeningLot(1_000, D("12.00"), date(2023, 1, 1)), account="x", recorded_at=NOON + timedelta(hours=1)
    )
    wallet_tx = placed(spend("s", later), later, ChainPlace(100, 3, NOON))
    result = run([HELD[0], *COIN, HELD[1], allocation, wallet_tx], wallets=WALLETS)
    assert result.opening_late == (LateOpening("open", NOON + timedelta(hours=1), NOON, "s"),)


def test_the_tracking_start_is_judged_by_a_received_coins_block_time() -> None:
    """The coin's block is dated half an hour before the tracking start, but it runs at the start, pushed
    by the block before it: it arrived before the start, so it draws from the pool (ADR 0046 §2)."""
    pool = Acquisition("P", "w", date(2024, 6, 1), "buy", 5_000, D("1.00"))
    before = received("r0", NOON, ChainPlace(100, 3, NOON))
    pushed = received("r", NOON, ChainPlace(101, 1, NOON - timedelta(minutes=30)))
    result = run([pool, before, pushed], wallets={"w": Wallet(NOON)})
    assert [(b.event, b.reason) for b in result.blocking if isinstance(b, Untraced)] == [
        ("r0", "unrecorded_receipt")
    ]
    assert [(d.received, d.lot, d.sats) for d in result.draws] == [("r", "P", 1_000)]


@pytest.mark.parametrize(
    "malformed",
    [
        {"also": None},
        {"also": ("x",)},
        {"leaving": "x"},
        {"inputs": None},
        {"inputs": ("x",)},
        {"outputs": ["x"]},
        {"inputs": (Spent("c0:0", BTC, 5),)},  # type: ignore[arg-type]
        {"inputs": (Spent("c0:0", BTC, ["w"]),)},  # type: ignore[arg-type]
        {"outputs": (Output(0, BTC // 2, PAY, account=[], event="s"),)},  # type: ignore[arg-type]
    ],
    ids=[
        "also-none",
        "also-item",
        "leaving",
        "inputs-none",
        "inputs-item",
        "outputs-list",
        "input-account-int",
        "input-account-list",
        "output-account-list",
    ],
)
def test_a_malformed_wallet_tx_is_refused_before_the_chain_checks(malformed: dict[str, Any]) -> None:
    """The chain checks read a wallet transaction's leaving events, inputs and outputs before its own
    check: malformed ones are refused, never a crash."""
    tx = replace(placed(spend("s", NOON), NOON, ChainPlace(100, 3, NOON)), **malformed)
    with pytest.raises(EngineError):
        run([*COIN, tx], wallets=WALLETS)


def test_an_override_moves_where_the_moment_may_start_adr0046() -> None:
    """ADR 0046 §6: an earlier override lets the moment be before the block time, never before itself."""
    early = NOON - timedelta(hours=1)
    ok = run([*COIN, placed(spend("s", early), early, ChainPlace(100, 3, NOON, early))], wallets=WALLETS)
    assert ok.allocations
    with pytest.raises(EngineError, match="before its block time"):
        too_early = early - timedelta(seconds=1)
        run(
            [*COIN, placed(spend("s", too_early), too_early, ChainPlace(100, 3, NOON, early))],
            wallets=WALLETS,
        )


@pytest.mark.parametrize(("override", "blocks"), [(None, False), (-30, True)], ids=["none", "earlier"])
def test_the_engines_crossing_check_starts_from_the_override_adr0046(
    override: int | None, blocks: bool
) -> None:
    """A withdrawal recorded ten minutes before the block time: no crossing, unless the user's override
    puts the chain event's start before it (ADR 0046 §6), which the caller's check would have caught."""
    withdrawal = Transfer("x", "ex", "w", DAY, NOON - timedelta(minutes=10), "withdrawal", 1_000)
    start = None if override is None else NOON + timedelta(minutes=override)
    moved = placed(
        spend("s", NOON + timedelta(minutes=20)),
        NOON + timedelta(minutes=20),
        ChainPlace(100, 3, NOON, start),
    )
    result = run(
        [Acquisition("e", "ex", date(2024, 1, 1), "buy", 1_000, D("1.00")), *COIN, withdrawal, moved],
        wallets=WALLETS,
    )
    crossed = [b.event for b in result.blocking if isinstance(b, Untraced) and b.reason == "chain_order"]
    assert crossed == (["txt1"] if blocks else [])


def test_an_earlier_override_is_the_raw_time_for_the_opening_deadline_adr0046() -> None:
    """§6: the deadline takes the earlier of the block time and the override."""
    later = NOON + timedelta(hours=2)
    allocation = opening(
        OpeningLot(1_000, D("12.00"), date(2023, 1, 1)), account="x", recorded_at=NOON - timedelta(minutes=30)
    )
    early = NOON - timedelta(hours=1)
    wallet_tx = placed(spend("s", later), later, ChainPlace(100, 3, NOON, early))
    result = run([HELD[0], *COIN, HELD[1], allocation, wallet_tx], wallets=WALLETS)
    assert result.opening_late == (LateOpening("open", NOON - timedelta(minutes=30), early, "s"),)


def test_a_wallet_transactions_recorded_time_is_its_block_time_before_an_earlier_override_adr0046() -> None:
    """§6: the factual checks keep the block time, though an earlier override starts the moment before it;
    a recorded time past both is still refused."""
    early = NOON - timedelta(hours=1)
    ok = run(
        [*COIN, placed(spend("s", early, raw_at=NOON), early, ChainPlace(100, 3, NOON, early))],
        wallets=WALLETS,
    )
    assert ok.allocations
    with pytest.raises(EngineError, match="recorded time is after its moment"):
        late = NOON + timedelta(seconds=1)
        run(
            [*COIN, placed(spend("s", early, raw_at=late), early, ChainPlace(100, 3, NOON, early))],
            wallets=WALLETS,
        )


def _moved_withdrawal(raw_at: datetime, chosen: datetime) -> list[Event]:
    """A withdrawal moved to its coin (ADR 0046 §3): it runs an hour before the block time, at the coin's
    earlier override (§6), recorded at the block time; the user chose the later lot before that."""
    early = NOON - timedelta(hours=1)
    return [
        Acquisition("e1", "x", date(2024, 1, 1), "buy", 1_000, D("10.00")),
        Acquisition("e2", "x", date(2024, 2, 1), "buy", 1_000, D("30.00")),
        Transfer(
            "wd",
            "x",
            "w",
            DAY,
            early,
            "withdrawal",
            1_000,
            100,
            (Pick("e2", 1_000),),
            chosen,
            coins=(Coin("c:0", 900, 900),),
            raw_at=raw_at,
        ),
    ]


def test_a_moved_withdrawals_choice_between_an_earlier_override_and_the_block_time_is_on_time_adr0046() -> (
    None
):
    """#485: the moved withdrawal is recorded at the earlier of its own time and its coin's block time,
    whatever the override; a choice made after the override but before the block time isn't late (§6: an
    override never makes an on-time choice late)."""
    chosen = NOON - timedelta(minutes=30)
    assert run(_moved_withdrawal(NOON, chosen), wallets=WALLETS).late == ()
    # judged against the override instead, the same choice would be late
    early = NOON - timedelta(hours=1)
    assert [w.disposal for w in run(_moved_withdrawal(early, chosen), wallets=WALLETS).late] == ["wd"]


def test_a_moved_withdrawals_recorded_time_more_than_the_override_range_after_its_moment_is_refused() -> None:
    """The allowance is the override's range (two hours), never more."""
    early = NOON - timedelta(hours=1)
    ok = early + timedelta(hours=2)
    assert run(_moved_withdrawal(ok, early), wallets=WALLETS).allocations is not None
    with pytest.raises(EngineError, match="recorded time is after its moment"):
        run(_moved_withdrawal(ok + timedelta(seconds=1), early), wallets=WALLETS)


def test_only_a_linked_arrival_may_be_recorded_after_its_moment_adr0046() -> None:
    """The allowance is a moved arrival's (one with linked coins): any other transfer recorded after its
    moment is still refused, however little."""
    early = NOON - timedelta(hours=1)
    plain = Transfer(
        "wd", "x", "w", DAY, early, "withdrawal", 1_000, 100, raw_at=early + timedelta(minutes=1)
    )
    with pytest.raises(EngineError, match="recorded time is after its moment"):
        run([Acquisition("e1", "x", date(2024, 1, 1), "buy", 1_000, D("10.00")), plain], wallets=WALLETS)


def test_a_moved_withdrawal_under_an_earlier_override_sets_the_opening_deadline_at_it_adr0046() -> None:
    """§6: the opening deadline takes the earlier of the override and the block time, for a moved arrival
    as for a chain event; its recorded time stays the block time for its own choice (#485)."""
    early = NOON - timedelta(hours=1)
    allocation = opening(
        OpeningLot(1_000, D("12.00"), date(2023, 1, 1)), account="x", recorded_at=NOON - timedelta(minutes=30)
    )
    moved = Transfer(
        "wd", "x", "w", DAY, early, "withdrawal", 1_000, 100, coins=(Coin("c:0", 900, 900),), raw_at=NOON
    )
    result = run([HELD[0], HELD[1], allocation, moved], wallets=WALLETS)
    assert result.opening_late == (LateOpening("open", NOON - timedelta(minutes=30), early, "wd"),)


def test_a_moved_withdrawal_near_the_calendars_end_is_checked_without_overflow() -> None:
    """The range check compares differences, so a moment within two hours of the last representable
    time is refused with the engine's own error, never an overflow."""
    end = datetime.max.replace(tzinfo=UTC) - timedelta(hours=1)
    moved = Transfer(
        "wd",
        "x",
        "w",
        end.date(),
        end,
        "withdrawal",
        1_000,
        100,
        coins=(Coin("c:0", 900, 900),),
        raw_at=end + timedelta(minutes=30),
    )
    late = replace(moved, at=end - timedelta(hours=2), raw_at=end + timedelta(minutes=30))
    with pytest.raises(EngineError, match="recorded time is after its moment"):
        run([Acquisition("e1", "x", date(2024, 1, 1), "buy", 1_000, D("10.00")), late], wallets=WALLETS)
    result = run([Acquisition("e1", "x", date(2024, 1, 1), "buy", 1_000, D("10.00")), moved], wallets=WALLETS)
    assert result.coins == (CoinLot("c:0", "e1@wd", 900),)


def _new_year_spend(blocks_2025: frozenset[str]) -> tuple[LateOpening, ...]:
    """A wallet spend whose block is at 2025-01-01 00:30 (UTC, the zone here) under an override an hour
    earlier, at 2024-12-31 23:30, so its tax date is 2024-12-31; an allocation is recorded at 00:45, after
    the block (#481)."""
    block = datetime(2025, 1, 1, 0, 30, tzinfo=UTC)
    early = block - timedelta(hours=1)
    eve = date(2024, 12, 31)
    leaving = Disposal("s", "w", eve, early, "spend", BTC // 2, D("50000.00"), raw_at=block)
    outs = (Output(0, BTC // 2, PAY, event="s"), change(1, BTC // 2 - FEE))
    wallet_tx = WalletTx(
        "txt1",
        "w",
        eve,
        early,
        "t1",
        (Spent("c0:0", BTC, "w"),),
        outs,
        leaving,
        (),
        ChainPlace(100, 3, block, early),
    )
    allocation = opening(
        OpeningLot(1_000, D("12.00"), date(2023, 1, 1)),
        account="x",
        recorded_at=block + timedelta(minutes=15),
    )
    wallets = {"w": Wallet(datetime(2024, 12, 1, tzinfo=UTC))}
    events: list[Event] = [HELD[0], *COIN, HELD[1], wallet_tx, allocation]
    return run(events, wallets=wallets, blocks_2025=blocks_2025).opening_late


def test_a_spend_whose_block_is_in_2025_counts_for_the_deadline_under_a_2024_override_481() -> None:
    """ADR 0046 §6, #481: an override across New Year's midnight dates the spend 2024-12-31, but its block
    is in 2025, so the spend still sets the opening allocation's deadline: at the earlier time, the
    override's. Without the flag the deadline would fall back to the return's due date, and the late
    allocation would pass unwarned."""
    early = datetime(2024, 12, 31, 23, 30, tzinfo=UTC)
    recorded = datetime(2025, 1, 1, 0, 45, tzinfo=UTC)
    assert _new_year_spend(frozenset({"txt1"})) == (LateOpening("open", recorded, early, "s"),)
    assert _new_year_spend(frozenset()) == ()


@pytest.mark.parametrize("bad", [{"a"}, frozenset({1})])
def test_blocks_2025_must_be_a_frozenset_of_ids_481(bad: object) -> None:
    with pytest.raises(EngineError, match="blocks_2025"):
        run([], blocks_2025=bad)  # type: ignore[arg-type]


def test_blocks_2025_naming_anything_but_a_wallet_tx_dated_2024_by_its_override_is_refused_481() -> None:
    """A caller's bug fails closed: an acquisition, or a wallet transaction with no override, named in
    `blocks_2025` is refused rather than moving the deadline; an id the run doesn't hold names nothing."""
    with pytest.raises(EngineError, match="blocks_2025 names it"):
        run([HELD[0]], blocks_2025=frozenset({"a"}))
    plain = placed(spend("s", NOON), NOON, ChainPlace(100, 3, NOON))
    with pytest.raises(EngineError, match="blocks_2025 names it"):
        run([*COIN, plain], wallets=WALLETS, blocks_2025=frozenset({"txt1"}))
    assert _new_year_spend(frozenset({"txt1", "never-seen"})) == _new_year_spend(frozenset({"txt1"}))


_BLOCK = datetime(2025, 1, 1, 0, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("on", "place"),
    [
        # a later override, though the event is dated 2024
        (date(2024, 12, 31), ChainPlace(100, 3, _BLOCK, _BLOCK + timedelta(minutes=30))),
        # dated 2025: it counts anyway, and naming it is a caller's bug
        (date(2025, 1, 1), ChainPlace(100, 3, _BLOCK, _BLOCK - timedelta(minutes=10))),
        # an override in 2025 in every zone: 2024 ends last at 2025-01-01 12:00 UTC (UTC-12), #587
        (
            date(2024, 12, 31),
            ChainPlace(
                100, 3, datetime(2025, 1, 1, 13, 30, tzinfo=UTC), datetime(2025, 1, 1, 12, tzinfo=UTC)
            ),
        ),
        # a block in 2024 in every zone: 2025 begins first at 2024-12-31 10:00 UTC (UTC+14)
        (
            date(2024, 12, 31),
            ChainPlace(
                100, 3, datetime(2024, 12, 31, 9, 59, tzinfo=UTC), datetime(2024, 12, 31, 9, tzinfo=UTC)
            ),
        ),
    ],
)
def test_blocks_2025_naming_a_wallet_tx_no_override_dates_from_2025_into_2024_is_refused_481(
    on: date, place: ChainPlace
) -> None:
    leaving = Disposal("s", "w", on, place.start, "spend", BTC // 2, D("50000.00"), raw_at=place.block_time)
    outs = (Output(0, BTC // 2, PAY, event="s"), change(1, BTC // 2 - FEE))
    wallet_tx = WalletTx(
        "txt1", "w", on, place.start, "t1", (Spent("c0:0", BTC, "w"),), outs, leaving, (), place
    )
    wallets = {"w": Wallet(datetime(2024, 12, 1, tzinfo=UTC))}
    with pytest.raises(EngineError, match="blocks_2025 names it"):
        run([*COIN, wallet_tx], wallets=wallets, blocks_2025=frozenset({"txt1"}))


@pytest.mark.parametrize(
    "place",
    [
        (100, 3, _BLOCK, _BLOCK - timedelta(hours=1)),
        ChainPlace(100, 3, _BLOCK, (_BLOCK - timedelta(hours=1)).replace(tzinfo=None)),
    ],
)
def test_a_named_wallet_tx_with_a_malformed_place_is_refused_as_the_engines_error_481(place: object) -> None:
    """Its place is checked before the new-year check reads it: a damaged one is the engine's own
    refusal, never an AttributeError or TypeError."""
    on = date(2024, 12, 31)
    early = _BLOCK - timedelta(hours=1)
    leaving = Disposal("s", "w", on, early, "spend", BTC // 2, D("50000.00"), raw_at=_BLOCK)
    outs = (Output(0, BTC // 2, PAY, event="s"), change(1, BTC // 2 - FEE))
    wallet_tx = WalletTx("txt1", "w", on, early, "t1", (Spent("c0:0", BTC, "w"),), outs, leaving, (), place)  # type: ignore[arg-type]
    wallets = {"w": Wallet(datetime(2024, 12, 1, tzinfo=UTC))}
    with pytest.raises(EngineError):  # whichever check finds it first; never AttributeError or TypeError
        run([*COIN, wallet_tx], wallets=wallets, blocks_2025=frozenset({"txt1"}))


def test_blocks_2025_takes_a_block_at_the_first_moment_of_2025_anywhere_481() -> None:
    """The bound is inclusive: a block at 2024-12-31 10:00 UTC is 2025-01-01 00:00 at UTC+14."""
    block = datetime(2024, 12, 31, 10, tzinfo=UTC)
    early = block - timedelta(hours=1)
    on = date(2024, 12, 31)
    leaving = Disposal("s", "w", on, early, "spend", BTC // 2, D("50000.00"), raw_at=block)
    outs = (Output(0, BTC // 2, PAY, event="s"), change(1, BTC // 2 - FEE))
    place = ChainPlace(100, 3, block, early)
    wallet_tx = WalletTx("txt1", "w", on, early, "t1", (Spent("c0:0", BTC, "w"),), outs, leaving, (), place)
    allocation = opening(OpeningLot(1_000, D("12.00"), date(2023, 1, 1)), account="x", recorded_at=block)
    wallets = {"w": Wallet(datetime(2024, 12, 1, tzinfo=UTC))}
    late = run(
        [HELD[0], *COIN, HELD[1], wallet_tx, allocation], wallets=wallets, blocks_2025=frozenset({"txt1"})
    )
    assert late.opening_late == (LateOpening("open", block, early, "s"),)


def test_blocks_2025_takes_an_override_at_the_last_moment_of_2024_anywhere_587() -> None:
    """The upper bound is exclusive: an override a second before 2025-01-01 12:00 UTC is still 2024-12-31
    at UTC-12, so a transaction dated 2024 by it, in a block an hour later, counts."""
    early = datetime(2025, 1, 1, 11, 59, 59, tzinfo=UTC)
    block = early + timedelta(hours=1)
    on = date(2024, 12, 31)
    leaving = Disposal("s", "w", on, early, "spend", BTC // 2, D("50000.00"), raw_at=block)
    outs = (Output(0, BTC // 2, PAY, event="s"), change(1, BTC // 2 - FEE))
    place = ChainPlace(100, 3, block, early)
    wallet_tx = WalletTx("txt1", "w", on, early, "t1", (Spent("c0:0", BTC, "w"),), outs, leaving, (), place)
    allocation = opening(OpeningLot(1_000, D("12.00"), date(2023, 1, 1)), account="x", recorded_at=block)
    wallets = {"w": Wallet(datetime(2024, 12, 1, tzinfo=UTC))}
    late = run(
        [HELD[0], *COIN, HELD[1], wallet_tx, allocation], wallets=wallets, blocks_2025=frozenset({"txt1"})
    )
    assert late.opening_late == (LateOpening("open", block, early, "s"),)
