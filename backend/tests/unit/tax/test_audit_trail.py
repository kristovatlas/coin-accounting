"""The audit trail (PLAN §8, M7; ADR 0008, ADR 0040, ADR 0041, ADR 0043, ADR 0044; T-503, T-508): each
event of the tax year with the lot movements the engine's `Result` records for it. Synthetic data and
hand-worked figures only."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from coinacct.tax.engine import (
    Acquisition,
    Allocation,
    Coin,
    Disposal,
    Drawn,
    EngineError,
    Event,
    FeeBasis,
    GiftGiven,
    Lot,
    Moved,
    OpeningAllocation,
    OpeningLot,
    Pick,
    PoolLot,
    Received,
    Spent,
    Transfer,
    UnknownBasis,
    Wallet,
    WalletTx,
    run,
)
from coinacct.tax.reports import NOT_RECORDED, POSITIONS, AuditTrail, Blocked, audit_trail
from coinacct.tax.rules import RULESET
from coinacct.tax.tracing import Output

D = Decimal
LATE = datetime(2026, 1, 1, 12, tzinfo=UTC)  # chosen after every 2025 event below: late


def noon(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 12, tzinfo=UTC)


def buy(id: str, account: str, on: date, sats: int, basis: str, **kw: Any) -> Acquisition:
    return Acquisition(id, account, on, kw.pop("kind", "buy"), sats, D(basis), **kw)


def dispose(  # noqa: PLR0913, PLR0917 - a disposal's own fields
    id: str, account: str, on: date, kind: Any, sats: int, proceeds: str, **kw: Any
) -> Disposal:
    return Disposal(id, account, on, noon(on), kind, sats, D(proceeds), **kw)


def move(  # noqa: PLR0913, PLR0917 - a transfer's own fields
    id: str, account: str, to: str, on: date, kind: Any, sats: int, **kw: Any
) -> Transfer:
    return Transfer(id, account, to, on, noon(on), kind, sats, **kw)


# w holds b1 (1,000 sats, $10) and b2 (1,000, $20) from 2024, and dust b3; 2025: income, a deposit to the
# exchange x with a 1-sat fee, a sale there, a late choice in w, a gift, and a withdrawal from e, an
# account without lots, with the basis the user gave its sats; one sale in 2026.
EVENTS: list[Event] = [
    buy("b1", "w", date(2024, 1, 1), 1_000, "10.00"),
    buy("b2", "w", date(2024, 6, 1), 1_000, "20.00"),
    buy("pay", "w", date(2025, 1, 15), 500, "5.00", kind="income"),
    # FIFO moves b1's 1,000 and one sat of b2: the fee is the last sat, all of that part, so b2's $0.02
    # joins b1's moved part (ADR 0043)
    move("d", "w", "x", date(2025, 2, 1), "deposit", 1_001, fee_sats=1),
    dispose("s1", "x", date(2025, 3, 1), "sell", 500, "100.00"),  # FIFO: half of b1@d
    # the user chose the income lot late; FIFO would have sold b2
    dispose("s2", "w", date(2025, 4, 1), "sell", 500, "50.00", picks=(Pick("pay", 500),), identified_at=LATE),
    dispose("g", "w", date(2025, 5, 1), "gift_out", 100, "0.00"),  # FIFO: 100 of b2's 999 sats
    move(
        "wd",
        "e",
        "w",
        date(2025, 6, 1),
        "withdrawal",
        300,
        missing_basis=D("3.00"),
        missing_acquired=date(2023, 1, 1),
    ),
    dispose("s3", "x", date(2026, 2, 1), "sell", 500, "120.00"),
]


def trail(events: list[Event], year: int = 2025, **kw: Any) -> AuditTrail | Blocked:
    kw.setdefault("blocking", ())
    return audit_trail(events, run(events, wallets=kw.pop("wallets", None)), year, **kw)


def built(events: list[Event], year: int = 2025, **kw: Any) -> AuditTrail:
    out = trail(events, year, **kw)
    assert isinstance(out, AuditTrail)
    return out


def test_the_trail_lists_the_years_events_in_order_with_their_lot_movements() -> None:
    out = built(EVENTS)
    assert [(m.event.id, m.kind) for m in out.movements] == [
        ("pay", "income"),
        ("d", "deposit"),
        ("s1", "sell"),
        ("s2", "sell"),
        ("g", "gift_out"),
        ("wd", "withdrawal"),
    ]
    pay, deposit, s1, s2, gift, withdrawal = out.movements
    assert pay.event == EVENTS[2]  # an acquisition's lot is the event itself
    assert (pay.allocations, pay.moves, pay.method, pay.late) == ((), (), None, None)
    assert deposit.moves == (Moved("d", "b1", "b1@d", "x", 1_000, D("10.02"), date(2024, 1, 1), 1, ("b2",)),)
    assert s1.allocations == (
        Allocation("s1", "b1@d", 500, D("5.01"), D("100.00"), date(2024, 1, 1), date(2025, 3, 1), True),
    )
    assert s2.allocations == (
        Allocation("s2", "pay", 500, D("5.00"), D("50.00"), date(2025, 1, 15), date(2025, 4, 1), False),
    )
    assert gift.gifts == (GiftGiven("g", "b2", 100, D("2.00"), date(2024, 6, 1), False),)
    assert gift.allocations == ()  # a gift given makes no Form 8949 row (ADR 0011)
    assert withdrawal.created == (
        Lot("wd@@unrecorded", "e", date(2023, 1, 1), 300, D("3.00"), False),
    )  # ADR 0009: the lot made for its unrecorded sats, which then moves
    assert withdrawal.moves == (
        Moved("wd", "wd@@unrecorded", "wd@@unrecorded@wd", "w", 300, D("3.00"), date(2023, 1, 1)),
    )
    assert (out.tax_year, out.ruleset, out.positions, out.not_recorded) == (
        2025,
        RULESET,
        POSITIONS,
        NOT_RECORDED,
    )


def test_each_disposal_and_transfer_says_how_its_lots_were_chosen_and_whether_late_adr0008() -> None:
    out = built(EVENTS)
    methods = {m.event.id: (m.method, m.late is not None, m.stale) for m in out.movements}
    assert methods == {
        "pay": (None, False, False),
        "d": ("fifo", False, False),
        "s1": ("fifo", False, False),
        "s2": ("specific_identification", True, False),
        "g": ("fifo", False, False),
        "wd": ("fifo", False, False),
    }
    (late,) = out.late
    s2 = out.movements[3]
    assert s2.late == late
    # the warning shows the standing method's figures: FIFO would have sold b2's 500 of its 999 sats
    assert [(a.lot, a.sats, a.basis) for a in late.standing] == [("b2", 500, D("10.00"))]


def test_a_stale_choice_is_marked_as_taking_fifo_adr0044() -> None:
    out = built(EVENTS, stale=["s1"])
    assert [m.event.id for m in out.movements if m.stale] == ["s1"]
    assert out.movements[2].method == "fifo"


@pytest.mark.parametrize(
    ("stale", "match"),
    [
        ("s1", "stale is a list or tuple of event ids"),
        ([1], "stale is a list or tuple of event ids"),
        (["nope"], "event 'nope': a stale choice"),
        (["pay"], "event 'pay': a stale choice"),  # an acquisition makes no choice
        (["s2"], "event 's2': a stale choice"),  # its choice was used, so it isn't stale
    ],
)
def test_a_stale_list_names_disposals_and_transfers_that_took_fifo(stale: Any, match: str) -> None:
    with pytest.raises(EngineError, match=match):
        trail(EVENTS, stale=stale)


def test_only_the_tax_years_events_are_listed() -> None:
    assert [m.event.id for m in built(EVENTS, 2024).movements] == ["b1", "b2"]
    assert [m.event.id for m in built(EVENTS, 2026).movements] == ["s3"]
    assert built(EVENTS, 2023).movements == ()
    assert built(EVENTS, 2026).late == built(EVENTS).late  # every late warning, as on Form 8949


def test_the_trail_is_blocked_while_anything_blocks_t509() -> None:
    gift = Acquisition("gi", "w", date(2024, 1, 2), "gift_in", 10, None, D("1.00"), date(2020, 1, 1))
    assert trail([EVENTS[0], gift, EVENTS[1]]) == Blocked((UnknownBasis("gi"),))
    assert trail(EVENTS, blocking=["the caller's"]) == Blocked(("the caller's",))
    assert trail([EVENTS[0], gift, EVENTS[1]], blocking=("x",)) == Blocked((UnknownBasis("gi"), "x"))


def test_the_trail_refuses_another_runs_result_a_year_without_rules_and_a_bad_blocking() -> None:
    with pytest.raises(EngineError, match="result is the engine's run of these events"):
        audit_trail(EVENTS, run(EVENTS[:3]), 2025, blocking=())
    with pytest.raises(EngineError, match="from 2013 to 2026"):
        trail(EVENTS, 2027)
    with pytest.raises(EngineError, match="blocking is a list or tuple"):
        trail(EVENTS, blocking="nothing")


def test_a_stopped_replay_is_shown_with_the_late_choice_it_judged_adr0040() -> None:
    # as in the replay's tests: the user moves a lot the engine created into x, the replay moves b1; a
    # withdrawal from x then has a basis for unrecorded sats in one run and not the other, so it stops
    events: list[Event] = [
        buy("b1", "w", date(2024, 1, 1), 10, "1.00"),
        move(
            "wd0", "e", "w", date(2025, 2, 1), "withdrawal", 10,
            missing_basis=D("2.00"), missing_acquired=date(2024, 6, 1),
        ),
        move(
            "t1", "w", "x", date(2025, 3, 1), "deposit", 10,
            picks=(Pick("wd0@@unrecorded@wd0", 10),), identified_at=LATE,
        ),
        dispose("s1", "x", date(2025, 3, 2), "sell", 10, "50.00"),
        move(
            "wd2", "x", "y", date(2025, 3, 3), "withdrawal", 10,
            missing_basis=D("3.00"), missing_acquired=date(2024, 7, 1),
        ),
    ]  # fmt: skip
    out = built(events)
    assert out.replay_stopped == "wd2"
    t1 = next(m for m in out.movements if m.event.id == "t1")
    assert (t1.method, t1.late is not None, t1.late.replayed if t1.late else None) == (
        "specific_identification",
        True,
        True,
    )
    assert [lot.id for m in out.movements for lot in m.created] == ["wd0@@unrecorded", "wd2@@unrecorded"]


RECORDED = datetime(2024, 12, 20, tzinfo=UTC)


def test_an_opening_allocation_lists_the_lots_it_replaced_and_its_warnings_adr0008() -> None:
    # x held a (600 sats, $6, 2023) and b (400, $8, 2024); the user allocates all $14 to 1,000 sats dated
    # 2023, which differs by date from what it replaced, and records it after the first 2025 sale: late
    opening = OpeningAllocation(
        "open", "x", date(2025, 1, 1), (OpeningLot(1_000, D("14.00"), date(2023, 5, 1)),),
        datetime(2025, 2, 1, tzinfo=UTC), "the actual unit method",
    )  # fmt: skip
    events: list[Event] = [
        buy("a", "x", date(2023, 5, 1), 600, "6.00"),
        buy("b", "x", date(2024, 5, 1), 400, "8.00"),
        buy("o", "v", date(2024, 5, 1), 10, "1.00"),  # replaced by v's own allocation, not x's
        opening,
        OpeningAllocation(
            "open_v",
            "v",
            date(2025, 1, 1),
            (OpeningLot(10, D("1.00"), date(2024, 5, 1)),),
            datetime(2025, 2, 1, tzinfo=UTC),
            "the actual unit method",
        ),
        dispose("s", "x", date(2025, 1, 10), "sell", 100, "5.00"),
    ]
    result = run(events)
    out = built(events)
    assert [(m.event.id, m.kind) for m in out.movements] == [
        ("open", "opening_allocation"),
        ("open_v", "opening_allocation"),
        ("s", "sell"),
    ]
    assert out.movements[0].replaced == (
        Lot("a", "x", date(2023, 5, 1), 600, D("6.00"), False),
        Lot("b", "x", date(2024, 5, 1), 400, D("8.00"), False),
    )
    assert out.movements[1].replaced == (Lot("o", "v", date(2024, 5, 1), 10, D("1.00"), False),)
    assert out.movements[0].method is None
    assert out.opening_late == result.opening_late
    assert [w.event for w in out.opening_late] == ["open", "open_v"]
    assert out.opening_differs == result.opening_differs != ()


WALLETS = {"w": Wallet(datetime(2025, 1, 1, tzinfo=UTC))}
PAY = b"\x00\x14pay"


def test_a_wallets_received_coin_and_spend_show_their_draws_fee_carry_and_coins_adr0041() -> None:
    # P1 and P2 are in w's pool; a coin received before the tracking start draws P1 600 and P2 400, and
    # a second P2 150, leaving P2 50 in the pool. In 2025 the first coin pays 900 sats, a 100-sat fee: the
    # coins identify the lots, P1 600 and P2 300, and the fee's 100 sats of P2 ($2) join P2's row (ADR 0043)
    received = Received("r1", "w", date(2024, 6, 1), noon(date(2024, 6, 1)), "a:0", 1_000)
    spend = dispose("s", "w", date(2025, 3, 1), "spend", 900, "90.00")
    tx = WalletTx(
        "tx1", "w", date(2025, 3, 1), noon(date(2025, 3, 1)), "t1",
        (Spent("a:0", 1_000, "w"),), (Output(0, 900, PAY, event="s"),), spend,
    )  # fmt: skip
    linked = buy("L", "w", date(2025, 4, 1), 50, "1.00", coins=(Coin("c:0", 50, 50),))
    events: list[Event] = [
        buy("P1", "w", date(2024, 1, 1), 600, "12.00"),
        buy("P2", "w", date(2024, 2, 1), 600, "12.00"),
        received,
        Received("r2", "w", date(2024, 7, 1), noon(date(2024, 7, 1)), "b:0", 150),
        tx,
        linked,
    ]
    in_2024 = built(events, 2024, wallets=WALLETS)
    assert [(m.event.id, m.kind) for m in in_2024.movements] == [
        ("P1", "buy"),
        ("P2", "buy"),
        ("r1", "received"),
        ("r2", "received"),
    ]
    assert in_2024.movements[2].draws == (Drawn("r1", "a:0", "P1", 600), Drawn("r1", "a:0", "P2", 400))
    assert in_2024.movements[3].draws == (Drawn("r2", "b:0", "P2", 150),)
    assert in_2024.pool == (PoolLot("w", "P2", 50),)  # left over: probably a duplicate or a sale
    out = built(events, wallets=WALLETS)
    assert [(m.event.id, m.kind, m.method) for m in out.movements] == [
        ("tx1", "wallet_tx", "coins"),
        ("L", "buy", None),
    ]
    assert [(a.lot, a.sats, a.basis, a.carried_fee) for a in out.movements[0].allocations] == [
        ("P1", 600, D("12.00"), 0),
        ("P2", 300, D("8.00"), 100),
    ]
    assert out.movements[1].event == linked  # with the coin its lot arrived on


CHOSEN = datetime(2025, 2, 15, 12, tzinfo=UTC)


def test_a_stale_choice_shows_the_choice_that_was_dropped_adr0044() -> None:
    """#385: a stale entry says which lots the user chose, and when, though the engine took FIFO."""
    dropped = ((Pick("b2@d", 500),), CHOSEN)
    out = built(EVENTS, stale=["s1"], dropped={"s1": dropped})
    shown = {m.event.id: (m.stale, m.dropped_picks, m.dropped_at) for m in out.movements}
    assert shown["s1"] == (True, (Pick("b2@d", 500),), CHOSEN)
    assert {k: v for k, v in shown.items() if k != "s1"} == {
        i: (False, None, None) for i in ("pay", "d", "s2", "g", "wd")
    }
    s1 = out.movements[2].event
    assert isinstance(s1, Disposal) and s1.picks is None  # the engine took FIFO: the choice is only shown


def test_an_unused_automatic_choice_is_marked_on_its_entry_adr0021() -> None:
    """#385: an event whose stored choice automatic mode set aside is told apart from one without."""
    out = built(EVENTS, automatic=["d", "g"])
    assert [m.event.id for m in out.movements if m.ignored_by_automatic] == ["d", "g"]
    assert {m.event.id: m.method for m in out.movements if m.ignored_by_automatic} == {
        "d": "fifo",
        "g": "fifo",
    }


def test_fifo_says_whether_it_was_the_accounts_standing_order_t508() -> None:
    """#385: x has a FIFO standing order and w none, so x's FIFO events take it and w's the fallback;
    a choice that was used is the user's whatever the account's order."""
    out = built(EVENTS, standing={"x": "fifo"})
    assert {m.event.id: (m.method, m.standing_order) for m in out.movements} == {
        "pay": (None, False),
        "d": ("fifo", False),  # w's
        "s1": ("fifo", True),  # x's
        "s2": ("specific_identification", False),
        "g": ("fifo", False),
        "wd": ("fifo", False),  # e's
    }
    w = built(EVENTS, standing={"w": "fifo"})
    assert [m.event.id for m in w.movements if m.standing_order] == ["d", "g"]  # s2's choice was used


def test_a_stale_choice_in_an_account_with_a_fifo_order_takes_that_order_391() -> None:
    """#391: s1's choice went stale in x, whose standing order is FIFO, so its entry says FIFO was x's
    order, not the fallback; w's events keep the fallback."""
    out = built(EVENTS, stale=["s1"], standing={"x": "fifo"})
    shown = {m.event.id: (m.method, m.stale, m.standing_order) for m in out.movements}
    assert shown["s1"] == ("fifo", True, True)
    assert (shown["d"], shown["g"]) == (("fifo", False, False), ("fifo", False, False))


def test_each_event_carries_the_txid_the_caller_gives_t503() -> None:
    """#386: the engine's events carry no txid, so the caller passes each stored event's."""
    txids = {"pay": "ab" * 32, "d": "cd" * 32, "s3": "ef" * 32}
    out = built(EVENTS, txids=txids)
    assert {m.event.id: m.txid for m in out.movements} == {
        "pay": "ab" * 32,
        "d": "cd" * 32,
        "s1": None,
        "s2": None,
        "g": None,
        "wd": None,
    }
    assert [m.txid for m in built(EVENTS, 2026, txids=txids).movements] == ["ef" * 32]
    assert not any("txid" in line for line in NOT_RECORDED)  # every event's is now shown


def test_a_wallet_transaction_carries_its_own_txid_adr0041() -> None:
    spend = dispose("s", "w", date(2025, 3, 1), "spend", 900, "90.00")
    tx = WalletTx(
        "tx1", "w", date(2025, 3, 1), noon(date(2025, 3, 1)), "t1",
        (Spent("a:0", 1_000, "w"),), (Output(0, 900, PAY, event="s"),), spend,
    )  # fmt: skip
    events: list[Event] = [
        buy("P1", "w", date(2024, 1, 1), 1_000, "12.00"),
        Received("r1", "w", date(2024, 6, 1), noon(date(2024, 6, 1)), "a:0", 1_000),
        tx,
    ]
    (m,) = built(events, wallets=WALLETS).movements
    assert (m.kind, m.txid, m.method, m.standing_order) == ("wallet_tx", "t1", "coins", False)


@pytest.mark.parametrize(
    ("kw", "match"),
    [
        ({"dropped": {"s1": ((Pick("b1", 1),), CHOSEN)}}, "event 's1': a dropped choice is a stale event's"),
        ({"dropped": [("s1", ())]}, "dropped maps stale events"),
        ({"stale": ["s1"], "dropped": {"s1": ((), CHOSEN)}}, "dropped maps stale events"),
        ({"stale": ["s1"], "dropped": {"s1": ((Pick("b1", 1),), datetime(2025, 1, 1))}}, "dropped maps"),
        ({"stale": ["s1"], "dropped": {"s1": (("b1",), CHOSEN)}}, "dropped maps stale events"),
        ({"stale": ["s1"], "dropped": {"s1": ((Pick("b1", 1),),)}}, "dropped maps stale events"),
        ({"automatic": "d"}, "automatic is a list or tuple of event ids"),
        ({"automatic": ["pay"]}, "event 'pay': a choice automatic mode didn't use"),
        ({"automatic": ["s2"]}, "event 's2': a choice automatic mode didn't use"),  # its choice was used
        ({"automatic": ["s1"], "stale": ["s1"]}, "event 's1': a choice automatic mode didn't use"),
        ({"standing": {"x": "specific_identification"}}, "standing maps accounts"),
        ({"standing": [("x", "fifo")]}, "standing maps accounts"),
        ({"txids": {"nope": "ab" * 32}}, "event 'nope': a txid is an event's of the run"),
        ({"txids": {"d": "AB" * 32}}, "txids maps events to their txids"),
        ({"txids": {"d": "ab" * 31}}, "txids maps events to their txids"),
        ({"txids": {"d": None}}, "txids maps events to their txids"),
    ],
)
def test_what_the_caller_passes_is_checked_against_the_run(kw: dict[str, Any], match: str) -> None:
    with pytest.raises(EngineError, match=match):
        trail(EVENTS, **kw)


def test_a_blocked_trail_is_blocked_whatever_the_callers_ids_say_t508() -> None:
    """#388: while anything blocks, the ids the caller passes aren't checked against the run, so the
    reply names what blocks it (with the stale warnings the caller adds), not a refusal. Their shapes
    are still checked."""
    gift = Acquisition("gi", "w", date(2024, 1, 2), "gift_in", 10, None, D("1.00"), date(2020, 1, 1))
    events = [EVENTS[0], gift, EVENTS[1]]
    inconsistent: dict[str, Any] = {
        "stale": ["nope"],
        "dropped": {"nope": ((Pick("b1", 1),), CHOSEN)},
        "automatic": ["b1"],
        "txids": {"gone": "ab" * 32},
    }
    assert trail(events, **inconsistent) == Blocked((UnknownBasis("gi"),))
    assert trail(EVENTS, blocking=["the caller's"], **inconsistent) == Blocked(("the caller's",))
    with pytest.raises(EngineError, match="stale is a list or tuple of event ids"):
        trail(events, stale="nope")
    with pytest.raises(EngineError, match="event 'nope': a stale choice"):
        trail(EVENTS, **inconsistent)  # unblocked, the same ids are refused


def test_each_entry_holds_exactly_the_runs_records_for_its_event_in_order() -> None:
    """#387: the records come from an index built once; each entry still has every record of its
    event, in the run's order, and nothing else."""
    result = run(EVENTS)
    out = built(EVENTS)
    for m in out.movements:
        i = m.event.id
        assert m.allocations == tuple(a for a in result.allocations if a.disposal == i)
        assert m.gifts == tuple(g for g in result.gifts if g.disposal == i)
        assert m.moves == tuple(x for x in result.moves if x.transfer == i)
        assert m.created == tuple(lot for lot in result.created if lot.id == f"{i}@@unrecorded")
    assert sum(len(m.allocations) for m in out.movements) == len(
        [a for a in result.allocations if a.disposed.year == 2025]
    )


def test_records_of_several_events_merge_back_into_the_runs_order() -> None:
    """#387: a wallet transaction with further leaving events blocks (ADR 0041 §3), so no trail lists
    their records yet; the index still merges them in the run's order, not event by event."""
    from coinacct.tax.reports import _by, _of  # noqa: PLC0415 - the merge isn't reachable through a trail

    index = _by(["a1", "b1", "a2", "b2"], lambda r: r[0])
    assert _of(index, ["b", "a"]) == ("a1", "b1", "a2", "b2")
    assert _of(index, ["b"]) == ("b1", "b2")
    assert _of(index, ["c"]) == ()


CHANGE = b"\x00\x14chg"


def fee_events(gift: bool) -> list[Event]:
    """Two linked buys whose coins one 2025 transaction spends with a 100-sat fee: a consolidation onto
    one change output, or a gift of 1,900 sats."""
    leaving = dispose("g", "w", date(2025, 3, 1), "gift_out", 1_900, "0.00") if gift else None
    out = (
        Output(0, 1_900, PAY, event="g")
        if gift
        else Output(0, 1_900, CHANGE, account="w", kind="self_custody")
    )
    tx = WalletTx(
        "tx1", "w", date(2025, 3, 1), noon(date(2025, 3, 1)), "t1",
        (Spent("a:0", 1_000, "w"), Spent("b:0", 1_000, "w")), (out,), leaving,
    )  # fmt: skip
    return [
        buy("L1", "w", date(2025, 1, 10), 1_000, "10.00", coins=(Coin("a:0", 1_000, 1_000),)),
        buy("L2", "w", date(2025, 1, 20), 1_000, "30.00", coins=(Coin("b:0", 1_000, 1_000),)),
        tx,
    ]


def test_a_consolidations_and_a_wallet_gifts_fee_basis_are_on_their_movement_293() -> None:
    # A consolidation's fee takes L1's first 100 sats ($1.00), which stay with L1 on the change; a gift's
    # outputs take the oldest sats first, so its fee is L2's last 100 ($3.00), whose basis isn't
    # recovered. Either way the trail says where it went (ADR 0043)
    (_, _, kept) = built(fee_events(gift=False), wallets=WALLETS).movements
    assert kept.kind == "wallet_tx"
    assert kept.fees == (FeeBasis("tx1", "L1", 100, D("1.00"), None, "L1", kept=True),)
    (_, _, given) = built(fee_events(gift=True), wallets=WALLETS).movements
    assert given.fees == (FeeBasis("g", "L2", 100, D("3.00"), None, None),)
    assert [g.lot for g in given.gifts] == ["L1", "L2"]
    # so the trail no longer lists them among what the engine doesn't record: only, where a gift lot's fee
    # joins another lot, the gift lot's other basis (ADR 0043)
    named = [line for line in NOT_RECORDED if "consolidation" in line or "wallet gift" in line]
    assert len(named) == 1
    assert named[0].endswith("for a consolidation's fee that joins another lot, the gift lot's other basis")
