"""A coin-traced wallet's 2025 opening allocation and the records it rests on (ADR 0041 §5, ADR 0052,
ADR 0008 §6, ADR 0009; T-508, T-509): a one-sat replacement, a gift's share of its loss basis, the
placeholder's own record, the coins one lot fills in turn, drawn sats on several spent coins, inherited
twin groups, and a withdrawal short of lots that links coins. Hand-worked figures, synthetic outpoints."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from coinacct.tax.engine import (
    Acquisition,
    Coin,
    Disposal,
    Event,
    Lot,
    MissingLots,
    OpeningLot,
    Spent,
    Transfer,
    UnknownBasis,
    Untraced,
    WalletTx,
    run,
)
from coinacct.tax.tracing import Output
from tests.unit.tax.test_engine_opening import opening
from tests.unit.tax.test_engine_opening_traced import (
    CHANGE,
    LINKED,
    PAY,
    WALLETS,
    _split_twins_then,
    at,
    coins,
    received,
)

D = Decimal
OPENING_DAY = date(2025, 1, 1)
TWIN = b"\x00\x14twn"


def in_2025(month: int, day: int) -> datetime:
    return datetime(2025, month, day, 12, tzinfo=UTC)


# A2 (1,000 sats, $20, no link) is drawn whole by two received coins: r:0 (700) then s:0 (300)
DRAWN_TWICE: list[Event] = [
    Acquisition("A2", "w", date(2024, 2, 1), "buy", 1_000, D("20.00")),
    received("r", "r:0", 700, 3, 1),
    received("s", "s:0", 300, 3, 2),
]


def test_a_lot_with_a_single_replaceable_sat_is_replaced() -> None:
    """A1's 600 are linked on k:0; A2's one sat is in the pool. The allocation's one sat replaces it: the
    pool then holds the allocated sat, not A2's as well."""
    events: list[Event] = [
        *LINKED[:2],
        Acquisition("A2", "w", date(2024, 2, 1), "buy", 1, D("0.01")),
        opening(OpeningLot(1, D("0.01"), date(2023, 1, 1)), account="w"),
    ]
    result = run(events, wallets=WALLETS)
    assert result.blocking == ()
    assert [(lot.id, lot.sats, lot.basis) for lot in result.replaced] == [("A2", 1, D("0.01"))]
    assert {(lot.id, lot.sats) for lot in result.holdings} == {("A1", 600), ("open@1", 1)}


def test_a_partly_linked_gifts_replaced_part_takes_its_share_of_the_loss_basis() -> None:
    """G, a gift of 1,000 sats (donor basis $10, FMV $6 at the gift): 400 linked on m:0, 600 drawn onto
    r:0. The allocation replaces the drawn 600 with their shares of both bases: $6.00 and $3.60, the
    loss basis still from the gift date."""
    events: list[Event] = [
        Acquisition(
            "G",
            "w",
            date(2024, 1, 1),
            "gift_in",
            1_000,
            D("10.00"),
            D("6.00"),
            date(2020, 1, 1),
            coins=(Coin("m:0", 400, 400),),
        ),
        received("rm", "m:0", 400, 1, 2),
        received("r", "r:0", 600, 3, 1),
        opening(OpeningLot(600, D("3.60"), date(2023, 1, 1)), account="w"),
    ]
    result = run(events, wallets=WALLETS)
    assert result.blocking == ()
    assert result.replaced == (
        Lot("G", "w", date(2020, 1, 1), 600, D("6.00"), False, D("3.60"), date(2024, 1, 1)),
    )
    assert coins(result) == {("m:0", "G", 400), ("r:0", "open@1", 600)}


def test_an_opening_placeholder_is_an_unknown_basis_lot_of_the_wallet_from_the_opening_day() -> None:
    """700 sats for A2's 1,000: they fill r:0, and s:0's 300 are a placeholder, a lot of `w` acquired on
    2025-01-01 with no basis known ($0.00, never long-term by itself), held on s:0."""
    events: list[Event] = [*DRAWN_TWICE, opening(OpeningLot(700, D("14.00"), date(2023, 1, 1)), account="w")]
    result = run(events, wallets=WALLETS)
    placeholder = Lot("open@@placeholder", "w", OPENING_DAY, 300, D("0.00"), False, None, None, True)
    assert result.blocking == (UnknownBasis("open@@placeholder"),)
    assert result.placeholders == (placeholder,)
    assert placeholder in result.holdings
    assert coins(result) == {("r:0", "open@1", 700), ("s:0", "open@@placeholder", 300)}


def test_an_opening_placeholder_moved_to_an_exchange_doesnt_count_as_lots_the_user_recorded() -> None:
    """The placeholder on s:0 is deposited to exchange x and sold there. A later withdrawal from x, now
    holding nothing, is of sats whose buys were never entered: a lot is created for them (ADR 0009),
    since the placeholder was the engine's, not a lot the user recorded."""
    deposit = Transfer("d", "w", "x", date(2025, 2, 1), in_2025(2, 1), "deposit", 300)
    paid = (Output(0, 300, PAY, account="x", event="d", kind="custodial"),)
    events: list[Event] = [
        *DRAWN_TWICE,
        opening(OpeningLot(700, D("14.00"), date(2023, 1, 1)), account="w"),
        WalletTx("t", "w", date(2025, 2, 1), in_2025(2, 1), "tx", (Spent("s:0", 300, "w"),), paid, deposit),
        Disposal("sx", "x", date(2025, 3, 1), in_2025(3, 1), "sell", 300, D("30.00")),
        Transfer("wd", "x", "y", date(2025, 4, 1), in_2025(4, 1), "withdrawal", 100),
    ]
    result = run(events, wallets=WALLETS)
    assert result.created == (
        Lot("wd@@unrecorded", "x", date(2025, 4, 1), 100, D("0.00"), False, None, None, True),
    )
    assert result.blocking == (UnknownBasis("open@@placeholder"), UnknownBasis("wd@@unrecorded"))


def test_one_allocated_lot_fills_each_coin_in_turn_until_its_sats_run_out() -> None:
    """One lot of 1,000 sats replaces A2's 1,000: 700 fill r:0, and the other 300 go on to s:0."""
    events: list[Event] = [
        *DRAWN_TWICE,
        opening(OpeningLot(1_000, D("20.00"), date(2023, 1, 1)), account="w"),
    ]
    result = run(events, wallets=WALLETS)
    assert result.blocking == ()
    assert coins(result) == {("r:0", "open@1", 700), ("s:0", "open@1", 300)}
    assert result.pool == ()


def test_drawn_sats_of_one_lot_on_two_spent_coins_all_stay_drawn() -> None:
    """r:0 and s:0, both drawn from A2, are consolidated into tx:0 (1,000). All of A2's sats there trace
    back to pool draws, so the allocation replaces all 1,000; none counts as linked."""
    inputs = (Spent("r:0", 700, "w"), Spent("s:0", 300, "w"))
    outs = (Output(0, 1_000, CHANGE, account="w", kind="self_custody"),)
    events: list[Event] = [
        *DRAWN_TWICE,
        WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", inputs, outs),
        opening(OpeningLot(1_000, D("20.00"), date(2023, 1, 1)), account="w"),
    ]
    result = run(events, wallets=WALLETS)
    assert result.blocking == ()
    assert [(lot.id, lot.sats) for lot in result.replaced] == [("A2", 1_000)]
    assert coins(result) == {("tx:0", "open@1", 1_000)}


def test_twins_with_an_inherited_group_keep_their_own_group_too() -> None:
    """tx:0 and tx:1 are uneven twins (ADR 0052). u spends tx:1 alone with B's linked n:0 and drawn s:0:
    its outputs inherit the twins' group, and its own twins u:1 and u:2 (325 each, all B) are uneven too,
    u:1 taking B's last linked 300. u:1 then moves on alone to x:0. The allocation blocks naming both
    groups: which of u:1 and u:2 held the linked sats depends on position alone, as for tx:0 and tx:1."""
    spend = (Spent("tx:1", 350, "w"), Spent("n:0", 350, "w"), Spent("s:0", 350, "w"))
    outs = (
        Output(0, 400, PAY, account="w", kind="self_custody"),
        Output(1, 325, TWIN, account="w", kind="self_custody"),
        Output(2, 325, TWIN, account="w", kind="self_custody"),
    )
    on = (Output(0, 325, CHANGE, account="w", kind="self_custody"),)
    events = _split_twins_then(
        Acquisition("B", "w", date(2024, 4, 10), "buy", 700, D("7.00"), coins=(Coin("n:0", 350, 350),)),
        received("rn", "n:0", 350, 4, 11),
        received("s", "s:0", 350, 4, 12),
        WalletTx("u", "w", date(2024, 5, 1), at(5, 1), "u", spend, outs),
        WalletTx("x", "w", date(2024, 6, 1), at(6, 1), "x", (Spent("u:1", 325, "w"),), on),
        opening(OpeningLot(700, D("7.00"), date(2023, 1, 1)), account="w"),
    )
    result = run(events, wallets=WALLETS)
    assert coins(result) == {
        ("tx:0", "A3", 350),
        ("u:0", "B", 50),
        ("u:0", "open@1", 350),
        ("u:2", "open@1", 325),
        ("x:0", "B", 300),
        ("x:0", "open@1", 25),
    }
    (block,) = [b for b in result.blocking if isinstance(b, Untraced)]
    assert (block.reason, block.outputs) == ("opening_identical_outputs", ("tx:0", "tx:1", "u:1", "u:2"))


def test_a_withdrawal_short_of_lots_links_only_the_sats_it_moved() -> None:
    """x holds 100 sats; a 300-sat withdrawal names c:0 (300) as their coin. The 200 it lacks block as
    missing lots, and c:0 holds the 100 that moved."""
    events: list[Event] = [
        Acquisition("A", "x", date(2024, 1, 1), "buy", 100, D("1.00")),
        Transfer(
            "wd", "x", "w", date(2024, 2, 1), at(2, 1), "withdrawal", 300, coins=(Coin("c:0", 300, 300),)
        ),
    ]
    result = run(events, wallets=WALLETS)
    assert result.blocking == (MissingLots("wd", 200, D("0.00")),)
    assert coins(result) == {("c:0", "A@wd", 100)}
