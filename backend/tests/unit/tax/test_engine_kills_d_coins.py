"""Lots on coins at their edges (ADR 0041 §1, §2.4, §4; ADR 0043): a lot linked across two outputs, a
one-sat lot in the pool, a fee's one sat taken by the standing method, a change fragment whose lot has
one sat elsewhere, and an unlinked gift's fee basis. Hand-worked figures."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from coinacct.tax.engine import (
    Acquisition,
    Coin,
    CoinLot,
    Drawn,
    Event,
    Pick,
    Received,
    Spent,
    Transfer,
    Wallet,
    WalletTx,
    run,
)
from tests.unit.tax.test_engine_kills_a_wallet_fees import gift
from tests.unit.tax.test_engine_wallets import AT, DAY, WALLETS, change

D = Decimal


def test_a_lot_linked_across_two_outputs_fills_the_second_with_its_rest_then_the_next_lot() -> None:
    # A (1,000) and B (500) arrive; c:0 takes 600 of A, c:1 A's other 400 and then B's 500
    events: list[Event] = [
        Acquisition("A", "x", date(2024, 1, 1), "buy", 1_000, D("10.00")),
        Acquisition("B", "x", date(2024, 2, 1), "buy", 500, D("10.00")),
        Transfer(
            "wd", "x", "w", DAY, AT, "withdrawal", 1_500, coins=(Coin("c:0", 600, 600), Coin("c:1", 900, 900))
        ),
    ]
    assert run(events, wallets=WALLETS).coins == (
        CoinLot("c:0", "A@wd", 600),
        CoinLot("c:1", "A@wd", 400),
        CoinLot("c:1", "B@wd", 500),
    )


def test_a_one_sat_lot_in_the_pool_is_drawn_by_a_coin_received_before_the_tracking_start() -> None:
    # ADR 0041 §4: P's one sat is on no coin, so the coin received before the tracking start draws it
    wallets = {"w": Wallet(datetime(2025, 6, 1, tzinfo=UTC))}
    events: list[Event] = [
        Acquisition("P", "w", date(2024, 1, 1), "buy", 1, D("1.00")),
        Received("r", "w", date(2025, 2, 1), datetime(2025, 2, 1, 12, tzinfo=UTC), "a:0", 1),
    ]
    result = run(events, wallets=wallets)
    assert result.draws == (Drawn("r", "a:0", "P", 1),)
    assert result.placeholders == ()
    assert result.blocking == ()


def test_a_fee_of_one_sat_takes_the_standing_methods_next_sat() -> None:
    # the user names the 50 arriving sats; the fee's 1 sat is the account's next by FIFO, from the
    # same lot (ADR 0043): its basis ($0.10) arrives with them
    events: list[Event] = [
        Acquisition("A", "x", date(2024, 1, 1), "buy", 100, D("10.00")),
        Transfer("t", "x", "y", DAY, AT, "withdrawal", 51, 1, picks=(Pick("A", 50),), identified_at=AT),
    ]
    result = run(events)
    assert [(m.into, m.sats, m.basis, m.carried_fee) for m in result.moves] == [("A@t", 50, D("5.10"), 1)]
    assert {lot.id: (lot.sats, lot.basis) for lot in result.holdings} == {
        "A": (49, D("4.90")),
        "A@t": (50, D("5.10")),
    }


def test_a_change_fragment_whose_lot_has_one_sat_in_the_pool_splits_off_with_the_fee_basis() -> None:
    # L1 (100 sats, $1) is all fee; its $1 joins L2's fragment on the change. L2 has 1 of its 1,000 sats
    # in the pool, so the fragment splits off first (ADR 0041 §2.4): $9.99 + $1 on the coin, $0.01 left
    events: list[Event] = [
        Acquisition("L1", "w", date(2024, 1, 1), "buy", 100, D("1.00"), coins=(Coin("a:0", 100, 100),)),
        Acquisition("L2", "w", date(2024, 2, 1), "buy", 1_000, D("10.00"), coins=(Coin("b:0", 999, 999),)),
        WalletTx(
            "tx",
            "w",
            DAY,
            AT,
            "t1",
            (Spent("a:0", 100, "w"), Spent("b:0", 999, "w")),
            (change(0, 999),),
            None,
        ),
    ]
    result = run(events, wallets=WALLETS)
    assert {lot.id: (lot.sats, lot.basis) for lot in result.holdings} == {
        "L2": (1, D("0.01")),
        "L2@tx#0": (999, D("10.99")),
    }
    assert result.coins == (CoinLot("t1:0", "L2@tx#0", 999),)


def test_an_unlinked_gifts_fee_passes_its_lower_basis_to_the_first_outputs_fragment_adr0043() -> None:
    # A (1,000, $10) and the gift B (1,000, $20 donor basis, $10 FMV) arrive; B's last 100 are the fee.
    # Only 600 of A are linked: B is on no coin, so its fee's lower basis ($1, not $2) joins A's fragment
    # on c:0 ($6 + $1)
    events: list[Event] = [
        Acquisition("A", "x", date(2024, 1, 1), "buy", 1_000, D("10.00")),
        gift("B", "x", date(2024, 2, 1), 1_000, ("20.00", "10.00")),
        Transfer("wd", "x", "w", DAY, AT, "withdrawal", 2_000, 100, coins=(Coin("c:0", 600, 600),)),
    ]
    result = run(events, wallets=WALLETS)
    assert {lot.id: (lot.sats, lot.basis, lot.loss_basis) for lot in result.holdings} == {
        "A@wd": (400, D("4.00"), None),
        "A@wd#0": (600, D("7.00"), None),
        "B@wd": (900, D("18.00"), D("9.00")),
    }
