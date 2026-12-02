"""Coin-traced wallets in the lot engine (ADR 0041 §1-§3, ADR 0043, ADR 0046 §1): the provisional FIFO
figures of a transaction that can't be traced, the order lots leave a coin in, a gift's fee basis on a
traced sale, and the accounts a chain event touches. Hand-worked figures."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from coinacct.tax.engine import (
    Acquisition,
    Allocation,
    ChainPlace,
    Coin,
    Disposal,
    Event,
    Moved,
    Spent,
    Transfer,
    Untraced,
    Wallet,
    WalletTx,
    run,
)
from coinacct.tax.tracing import Output

BTC = 100_000_000
D = Decimal
DAY = date(2025, 3, 1)
AT = datetime(2025, 3, 1, 12, tzinfo=UTC)
PAY = b"\x00\x14pay"
CHANGE = b"\x00\x14chg"
DEST = b"\x00\x14dst"
START = datetime(2025, 1, 1, tzinfo=UTC)
WALLETS = {"w": Wallet(START), "v": Wallet(START)}

# a 1 BTC coin holding L1 (0.4, oldest, $10,000) and L2 (0.6, $30,000)
COIN: list[Event] = [
    Acquisition(
        "L1", "w", date(2024, 1, 1), "buy", 40_000_000, D("10000.00"), coins=(Coin("c0:0", 40_000_000, BTC),)
    ),
    Acquisition(
        "L2", "w", date(2024, 2, 1), "buy", 60_000_000, D("30000.00"), coins=(Coin("c0:0", 60_000_000, BTC),)
    ),
]


def wtx(leaving: Disposal | Transfer | None, outputs: list[Output], **kw: Any) -> WalletTx:
    return WalletTx(
        kw.pop("id", "tx1"),
        kw.pop("account", "w"),
        DAY,
        AT,
        "t1",
        kw.pop("inputs", (Spent("c0:0", BTC, "w"),)),
        tuple(outputs),
        leaving,
        kw.pop("also", ()),
        kw.pop("place", None),
    )


def change(vout: int, sats: int) -> Output:
    return Output(vout, sats, CHANGE, account="w", kind="self_custody")


def held(result: Any, account: str) -> list[tuple[str, int, Decimal]]:
    return [(lot.id, lot.sats, lot.basis) for lot in result.holdings if lot.account == account]


# An output to no one recorded can't be traced (`unclassified_output`): the sale is figured by FIFO, its
# fee's basis on its row (ADR 0043), and the unrecorded output's sats leave by FIFO after it


@pytest.mark.parametrize("fee", [10_000, 0])
def test_an_untraceable_sale_is_figured_by_fifo_with_its_fee_and_the_stray_output(fee: int) -> None:
    # 0.5 BTC sold for $50,000; a 1-sat output to no one; the fee, then the change. FIFO: L1's 0.4 and
    # L2's 0.1 for the sale, the fee's sats of L2 (its share of L2's basis joins L2's row), then the
    # stray sat of L2 ($0.0005, rounded to $0.00)
    sale = Disposal("d", "w", DAY, AT, "sell", 50_000_000, D("50000.00"))
    outputs = [Output(0, 50_000_000, PAY, event="d"), change(1, 49_999_999 - fee), Output(2, 1, DEST)]
    result = run([*COIN, wtx(sale, outputs)], wallets=WALLETS)
    assert result.blocking == (Untraced("tx1", "unclassified_output", "output 2 has no recorded event"),)
    fee_basis = D("5.00") if fee else D("0.00")
    carried = ("L2",) if fee else ()
    assert [
        (a.lot, a.sats, a.basis, a.proceeds, a.carried_fee, a.carried_from) for a in result.allocations
    ] == [
        ("L1", 40_000_000, D("10000.00"), D("40000.00"), 0, ()),
        ("L2", 10_000_000, D("5000.00") + fee_basis, D("10000.00"), fee, carried),
    ]
    assert held(result, "w") == [("L2", 49_999_999 - fee, D("25000.00") - fee_basis)]
    assert result.coins == ()  # the untraced wallet's coin records are dropped


def test_an_untraceable_deposit_carries_its_own_fee_and_the_stray_output_leaves_by_fifo() -> None:
    # A deposit of 0.5 BTC with a 0.0001 fee (its fee_sats) and a 1-sat output to no one: the deposit
    # moves L1's 0.4 and L2's 0.1001 by FIFO (the fee's basis arrives with L2's part), then the stray
    # sat leaves L2
    dep = Transfer("dep", "w", "x", DAY, AT, "deposit", 50_010_000, fee_sats=10_000)
    outputs = [
        Output(0, 50_000_000, DEST, account="x", event="dep", kind="custodial"),
        change(1, 49_989_999),
        Output(2, 1, PAY),
    ]
    result = run([*COIN, wtx(dep, outputs)], wallets=WALLETS)
    assert result.blocking == (Untraced("tx1", "unclassified_output", "output 2 has no recorded event"),)
    assert held(result, "w") == [("L2", 49_989_999, D("24995.00"))]
    assert held(result, "x") == [
        ("L1@dep", 40_000_000, D("10000.00")),
        ("L2@dep", 10_000_000, D("5005.00")),
    ]


def test_a_transaction_with_a_further_deposit_figures_both_by_fifo() -> None:
    # A spend and a deposit in one transaction: unsupported, so it blocks (ADR 0041 §3), each figured by
    # FIFO in turn, the fee's sats leaving with what remains
    spend = Disposal("d", "w", DAY, AT, "spend", 30_000_000, D("30000.00"))
    dep = Transfer("dep", "w", "x", DAY, AT, "deposit", 20_000_000)
    outputs = [
        Output(0, 30_000_000, PAY, event="d"),
        Output(1, 20_000_000, DEST, account="x", event="dep", kind="custodial"),
        change(2, 49_990_000),
    ]
    result = run([*COIN, wtx(spend, outputs, also=(dep,))], wallets=WALLETS)
    assert result.blocking == (Untraced("tx1", "several_leaving_events", "leaving events 'd', 'dep'"),)
    assert [(a.lot, a.sats, a.basis) for a in result.allocations] == [("L1", 30_000_000, D("7500.00"))]
    assert result.moves == (
        Moved("dep", "L1", "L1@dep", "x", 10_000_000, D("2500.00"), date(2024, 1, 1)),
        Moved("dep", "L2", "L2@dep", "x", 10_000_000, D("5000.00"), date(2024, 2, 1)),
    )
    assert held(result, "w") == [("L2", 49_990_000, D("24995.00"))]


def test_a_coin_from_outside_blocks_in_tracing_and_the_sale_is_still_figured() -> None:
    # A coin that isn't the user's among the inputs: tracing blocks (`shared`); the sale is figured by
    # FIFO provisionally. The chain place makes the engine read the accounts it touches first: an input
    # of no account is no account to check
    sale = Disposal("d", "w", DAY, AT, "sell", 50_000_000, D("50000.00"))
    inputs = (Spent("c0:0", BTC, "w"), Spent("f0:0", 5_000, None))
    outputs = [Output(0, 50_000_000, PAY, event="d"), change(1, 49_995_000)]
    place = ChainPlace(900_000, 1, datetime(2025, 3, 1, 11, tzinfo=UTC))
    result = run([*COIN, wtx(sale, outputs, inputs=inputs, place=place)], wallets=WALLETS)
    assert result.blocking == (Untraced("tx1", "shared", "input 1 isn't the user's"),)
    assert [(a.disposal, a.lot, a.sats) for a in result.allocations] == [
        ("d", "L1", 40_000_000),
        ("d", "L2", 10_000_000),
    ]


def test_a_chain_event_spending_only_another_wallets_coin_still_touches_its_own_account() -> None:
    # ADR 0046 §1: a withdrawal into w recorded at noon, then w's transaction whose block time is 11:00:
    # it touches w, its own account, even though its one input is v's, so it blocks (`chain_order`)
    events: list[Event] = [
        Acquisition("b", "x", date(2024, 1, 1), "buy", 1_000, D("1.00")),
        Transfer("wd", "x", "w", DAY, AT, "withdrawal", 1_000),
        wtx(
            None,
            [Output(0, 4_000, PAY)],
            inputs=(Spent("v0:0", 5_000, "v"),),
            place=ChainPlace(900_000, 1, datetime(2025, 3, 1, 11, tzinfo=UTC)),
        ),
    ]
    result = run(events, wallets=WALLETS)
    assert result.blocking == (
        Untraced("tx1", "chain_order", "it runs after 'wd', recorded after its block"),
        Untraced("tx1", "several_accounts", "input 0 is from account 'v'"),
    )


def test_lots_of_one_date_leave_a_coin_by_their_event_id_not_their_moved_id() -> None:
    # ADR 0041 §2: lots leave a coin by the date they reached the user, then their event id. A's part
    # moved in by t (lot A@t, event A) and the lot A-b both date from 2024-01-01: A comes before A-b,
    # so the payment takes A@t, and the fee's sats of A-b ($2.00) join its row (ADR 0043)
    events: list[Event] = [
        Acquisition("A", "x", date(2024, 1, 1), "buy", 10_000_000, D("1000.00")),
        Acquisition(
            "A-b", "w", date(2024, 1, 1), "buy", 20_000_000, D("4000.00"),
            coins=(Coin("c0:0", 20_000_000, 30_000_000),),
        ),
        Transfer(
            "t", "x", "w", date(2025, 2, 1), datetime(2025, 2, 1, 12, tzinfo=UTC), "withdrawal", 10_000_000,
            coins=(Coin("c0:0", 10_000_000, 30_000_000),),
        ),
        wtx(
            Disposal("d", "w", DAY, AT, "sell", 10_000_000, D("9000.00")),
            [Output(0, 10_000_000, PAY, event="d"), change(1, 19_990_000)],
            inputs=(Spent("c0:0", 30_000_000, "w"),),
        ),
    ]  # fmt: skip
    result = run(events, wallets=WALLETS)
    assert result.blocking == ()
    assert [(a.lot, a.sats, a.basis, a.carried_from) for a in result.allocations] == [
        ("A@t", 10_000_000, D("1002.00"), ("A-b",))
    ]


def test_a_gifts_sale_over_two_outputs_takes_its_fee_basis_on_both_bases() -> None:
    # A gift (donor basis $10,000, FMV $6,000 at the gift) on a 1 BTC coin; 0.5 BTC sold for $1,000, paid
    # over two outputs, with a 0.0001 fee. One row for the lot's 0.5 BTC ($5,000 and $3,000); the fee's
    # sats of the same lot add $1.00 and $0.60 to its two bases (ADR 0043). $1,000 is below the loss
    # basis: a loss against the FMV, from the gift date (IRC §1015(a))
    gift = Acquisition(
        "G", "w", date(2024, 6, 1), "gift_in", BTC, D("10000.00"), D("6000.00"), date(2020, 1, 1),
        coins=(Coin("c0:0", BTC, BTC),),
    )  # fmt: skip
    sale = Disposal("d", "w", DAY, AT, "sell", 50_000_000, D("1000.00"))
    outputs = [
        Output(0, 30_000_000, PAY, event="d"),
        Output(1, 20_000_000, DEST, event="d"),
        change(2, 49_990_000),
    ]
    result = run([gift, wtx(sale, outputs)], wallets=WALLETS)
    assert result.blocking == ()
    assert result.allocations == (
        Allocation(
            "d", "G", 50_000_000, D("3000.60"), D("1000.00"), date(2024, 6, 1), DAY, False, "fmv_at_gift",
            lot_basis=D("5001.00"), lot_loss_basis=D("3000.60"), carried_fee=10_000, carried_from=("G",),
        ),
    )  # fmt: skip
