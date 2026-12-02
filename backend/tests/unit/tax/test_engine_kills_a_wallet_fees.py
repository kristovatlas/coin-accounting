"""Fee basis in coin-traced wallets (ADR 0041 §2, §4; ADR 0043): a linked withdrawal's fee onto its coins,
a consolidation's fee onto its change, an untraceable transaction's fee by FIFO, and links refused.
Hand-worked figures."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal

from coinacct.tax.engine import (
    Acquisition,
    Coin,
    Disposal,
    Event,
    Moved,
    Spent,
    Transfer,
    Untraced,
    run,
)
from coinacct.tax.tracing import Output
from tests.unit.tax.test_engine_wallets import (
    AT,
    BTC,
    COIN,
    DAY,
    DEST,
    EXCHANGE_LOT,
    PAY,
    WALLETS,
    change,
    wtx,
)

D = Decimal
DONOR = date(2020, 1, 1)


def gift(id: str, account: str, on: date, sats: int, bases: tuple[str, str]) -> Acquisition:
    """A gift received of a 2020 lot: `bases` is the donor's basis and the FMV at the gift."""
    donor, fmv = bases
    return Acquisition(id, account, on, "gift_in", sats, D(donor), D(fmv), DONOR)


def bases(events: list[Event]) -> dict[str, tuple[int, Decimal, Decimal | None]]:
    return {lot.id: (lot.sats, lot.basis, lot.loss_basis) for lot in run(events, wallets=WALLETS).holdings}


# A linked withdrawal's fee (ADR 0043)


def test_a_split_off_fragment_with_the_fee_basis_is_spent_from_its_wallet() -> None:
    # the fee's $1 joins e1@wd#0, the fragment split off onto c:0 ($5 + $1); spending c:0 sells it
    wd = Transfer(
        "wd",
        "x",
        "w",
        DAY,
        AT,
        "withdrawal",
        1_000,
        100,
        coins=(Coin("c:0", 500, 500), Coin("c:1", 400, 400)),
    )
    sale = wtx(
        Disposal("s", "w", DAY, AT, "sell", 500, D("7.00")),
        [Output(0, 500, PAY, event="s")],
        id="tx2",
        txid="t2",
        inputs=(Spent("c:0", 500, "w"),),
    )
    result = run([*EXCHANGE_LOT, wd, sale], wallets=WALLETS)
    assert [(a.lot, a.sats, a.basis, a.proceeds) for a in result.allocations] == [
        ("e1@wd#0", 500, D("6.00"), D("7.00"))
    ]
    assert {lot.id: (lot.sats, lot.basis) for lot in result.holdings} == {"e1@wd": (400, D("4.00"))}


def test_a_fragment_is_named_by_the_vout_after_its_outpoints_last_colon() -> None:
    """The engine accepts any outpoint with a colon. A fragment is named by what follows the last one,
    so a txid with a colon of its own doesn't change the name (`_fee_onto_coins`)."""
    wd = Transfer(
        "wd",
        "x",
        "w",
        DAY,
        AT,
        "withdrawal",
        1_000,
        100,
        coins=(Coin("a:b:0", 500, 500), Coin("a:b:1", 400, 400)),
    )
    sale = wtx(
        Disposal("s", "w", DAY, AT, "sell", 500, D("7.00")),
        [Output(0, 500, PAY, event="s")],
        id="tx2",
        txid="t2",
        inputs=(Spent("a:b:0", 500, "w"),),
    )
    result = run([*EXCHANGE_LOT, wd, sale], wallets=WALLETS)
    assert [(a.lot, a.sats, a.basis, a.proceeds) for a in result.allocations] == [
        ("e1@wd#0", 500, D("6.00"), D("7.00"))
    ]


def test_an_all_fee_lot_joins_the_oldest_fragment_on_the_first_output_not_the_first_by_name() -> None:
    # Z reached the user first, A later: F's $1 (all fee) joins Z@wd, though "A@wd" sorts first by name
    events: list[Event] = [
        Acquisition("Z", "x", date(2024, 1, 1), "buy", 500, D("5.00")),
        Acquisition("A", "x", date(2024, 2, 1), "buy", 500, D("6.00")),
        Acquisition("F", "x", date(2024, 3, 1), "buy", 100, D("1.00")),
        Transfer("wd", "x", "w", DAY, AT, "withdrawal", 1_100, 100, coins=(Coin("c:0", 1_000, 1_000),)),
    ]
    assert bases(events) == {"Z@wd": (500, D("6.00"), None), "A@wd": (500, D("6.00"), None)}


def test_an_unlinked_lots_fee_basis_joins_the_split_off_fragment_on_the_first_output() -> None:
    # A 1,000 and B 900 arrive, B's last 100 the fee ($2). Only 600 of A are linked, on c:0: A's fragment
    # there splits off ($6) and takes the fee's $2; A's 400 in the pool keep $4; B@wd keeps its $18
    events: list[Event] = [
        Acquisition("A", "x", date(2024, 1, 1), "buy", 1_000, D("10.00")),
        Acquisition("B", "x", date(2024, 2, 1), "buy", 1_000, D("20.00")),
        Transfer("wd", "x", "w", DAY, AT, "withdrawal", 2_000, 100, coins=(Coin("c:0", 600, 600),)),
    ]
    result = run(events, wallets=WALLETS)
    assert {lot.id: (lot.sats, lot.basis) for lot in result.holdings} == {
        "A@wd": (400, D("4.00")),
        "A@wd#0": (600, D("8.00")),
        "B@wd": (900, D("18.00")),
    }
    assert result.moves == (
        Moved("wd", "A", "A@wd", "w", 1_000, D("12.00"), date(2024, 1, 1), 100, ("B",)),
        Moved("wd", "B", "B@wd", "w", 900, D("18.00"), date(2024, 2, 1)),
    )


def test_an_all_fee_lots_basis_joins_the_split_off_fragment_on_the_first_output() -> None:
    # A 1,000 arrives, 600 of it linked; F (100, $3) is all fee: its $3 joins A's fragment on c:0
    events: list[Event] = [
        Acquisition("A", "x", date(2024, 1, 1), "buy", 1_000, D("10.00")),
        Acquisition("F", "x", date(2024, 2, 1), "buy", 100, D("3.00")),
        Transfer("wd", "x", "w", DAY, AT, "withdrawal", 1_100, 100, coins=(Coin("c:0", 600, 600),)),
    ]
    assert bases(events) == {"A@wd": (400, D("4.00"), None), "A@wd#0": (600, D("9.00"), None)}


def test_a_gifts_own_fee_keeps_both_its_bases_on_the_linked_coin_irc1015() -> None:
    # a gift ($100 donor basis, $50 FMV) withdrawn with a 100-sat fee: the fee's $10 and $5 join the
    # moved part's $90 and $45, each on its own basis
    events: list[Event] = [
        gift("g", "x", date(2024, 3, 1), 1_000, ("100.00", "50.00")),
        Transfer("wd", "x", "w", DAY, AT, "withdrawal", 1_000, 100, coins=(Coin("c:0", 900, 900),)),
    ]
    assert bases(events) == {"g@wd": (900, D("100.00"), D("50.00"))}


# Links refused (ADR 0041 §1): the fee's basis then stays with the moved part


def test_a_withdrawal_linking_a_spent_coin_blocks_and_keeps_its_fee_basis_on_the_moved_part() -> None:
    spend = wtx(
        Disposal("s", "w", DAY, AT, "spend", BTC // 2, D("50000.00")),
        [Output(0, BTC // 2, PAY, event="s"), change(1, 49_990_000)],
    )
    wd = Transfer("wd", "x", "w", DAY, AT, "withdrawal", 1_000, 100, coins=(Coin("c0:0", 900, BTC),))
    result = run([*EXCHANGE_LOT, *COIN, spend, wd], wallets=WALLETS)
    assert Untraced("wd", "bad_link", "c0:0 was spent already") in result.blocking
    assert {lot.id: (lot.sats, lot.basis) for lot in result.holdings if lot.id.startswith("e1")} == {
        "e1@wd": (900, D("10.00"))
    }


def test_a_withdrawal_linking_more_than_an_outputs_value_blocks_and_keeps_its_fee_basis() -> None:
    wd = Transfer("wd", "x", "w", DAY, AT, "withdrawal", 1_000, 100, coins=(Coin("c:0", 900, 800),))
    result = run([*EXCHANGE_LOT, wd], wallets=WALLETS)
    assert result.blocking == (
        Untraced("wd", "bad_link", "c:0 would hold 900 sats of lots, more than its 800"),
    )
    assert {lot.id: (lot.sats, lot.basis) for lot in result.holdings} == {"e1@wd": (900, D("10.00"))}


def test_a_link_to_several_spent_coins_names_them_all() -> None:
    # t1 splits c0:0 into two change coins and t2 spends both: a later link to them blocks, naming each
    split = wtx(None, [change(0, 40_000_000), change(1, 59_990_000)])
    joined = wtx(
        None,
        [change(0, 99_980_000)],
        id="tx2",
        txid="t2",
        inputs=(Spent("t1:0", 40_000_000, "w"), Spent("t1:1", 59_990_000, "w")),
    )
    late_link = Acquisition(
        "L3",
        "w",
        date(2025, 4, 1),
        "buy",
        2,
        D("1.00"),
        coins=(Coin("t1:0", 1, 40_000_000), Coin("t1:1", 1, 59_990_000)),
    )
    result = run([*COIN, split, joined, late_link], wallets=WALLETS)
    assert Untraced("L3", "bad_link", "t1:0, t1:1 was spent already") in result.blocking


# A traced transfer's outputs (ADR 0041 §2.3)


def test_a_lot_on_two_destination_outputs_moves_in_the_canonical_order_largest_first() -> None:
    # L (1 BTC, $100,000) pays 0.1 BTC on vout 0 and 0.4 on vout 1 to v: the larger output is filled
    # first, and the fee's $10 stays on it
    events: list[Event] = [
        Acquisition("L", "w", date(2024, 1, 1), "buy", BTC, D("100000.00"), coins=(Coin("c0:0", BTC, BTC),))
    ]
    fee = 10_000
    move = Transfer("x", "w", "v", DAY, AT, "self_transfer", 50_000_000 + fee, fee)
    outs = [
        Output(0, 10_000_000, DEST, account="v", kind="self_custody", event="x"),
        Output(1, 40_000_000, DEST, account="v", kind="self_custody", event="x"),
        change(2, BTC - 50_000_000 - fee),
    ]
    result = run([*events, wtx(move, outs)], wallets=WALLETS)
    assert result.moves == (
        Moved("x", "L", "L@x#1", "v", 40_000_000, D("40010.00"), date(2024, 1, 1), fee),
        Moved("x", "L", "L@x#0", "v", 10_000_000, D("10000.00"), date(2024, 1, 1)),
    )


# A consolidation's fee onto its change (ADR 0043)


def test_a_consolidated_gifts_own_fee_moves_both_its_bases_onto_the_split_off_change() -> None:
    # g ($100 / $50 FMV, 1,000 sats) has 600 on a:0 and 400 in the pool. a:0 consolidates into 500 change
    # and a 100 fee: the fee takes $10 / $5, the change fragment splits off ($50 / $25) and takes both,
    # gain on gain and loss on loss: $60 / $30. The pool keeps $40 / $20
    events: list[Event] = [
        replace(gift("g", "w", date(2024, 3, 1), 1_000, ("100.00", "50.00")), coins=(Coin("a:0", 600, 600),)),
        wtx(None, [change(0, 500)], inputs=(Spent("a:0", 600, "w"),)),
    ]
    assert bases(events) == {
        "g": (400, D("40.00"), D("20.00")),
        "g@tx1#0": (500, D("60.00"), D("30.00")),
    }


def test_a_gift_fee_lots_lower_basis_joins_another_gifts_change_on_both_bases_adr0043() -> None:
    # f ($10 / $4 FMV, 100 sats, oldest) is all fee; its lower basis, $4, joins g's ($100 / $50) gain and
    # loss bases alike: $104 / $54
    events: list[Event] = [
        replace(gift("f", "w", date(2024, 1, 1), 100, ("10.00", "4.00")), coins=(Coin("a:0", 100, 1_100),)),
        replace(
            gift("g", "w", date(2024, 3, 1), 1_000, ("100.00", "50.00")), coins=(Coin("a:0", 1_000, 1_100),)
        ),
        wtx(None, [change(0, 1_000)], inputs=(Spent("a:0", 1_100, "w"),)),
    ]
    assert bases(events) == {"g": (1_000, D("104.00"), D("54.00"))}


# An untraceable transaction, by FIFO (ADR 0043's whole-wallet FIFO rule)


def test_an_untraceable_consolidations_all_fee_gift_passes_its_lower_basis_on_both_bases() -> None:
    # the fee takes all of f ($10 / $4): its $4 joins g, the oldest remaining lot, on both its bases
    events: list[Event] = [
        gift("f", "w", date(2024, 1, 1), 100, ("10.00", "4.00")),
        gift("g", "w", date(2024, 2, 1), 2_000, ("100.00", "50.00")),
        wtx(None, [change(0, 900)], inputs=(Spent("b:0", 1_000, "w"),)),
    ]
    assert bases(events) == {"g": (2_000, D("104.00"), D("54.00"))}


def test_an_untraceable_consolidations_fee_that_uses_up_the_last_lot_leaves_nothing() -> None:
    # 50 known sats, all to the 100-sat fee: no lot remains for their basis
    events: list[Event] = [
        Acquisition("L1", "w", date(2024, 1, 1), "buy", 50, D("0.50")),
        wtx(None, [change(0, 900)], inputs=(Spent("b:0", 1_000, "w"),)),
    ]
    result = run(events, wallets=WALLETS)
    assert result.holdings == ()
    assert [(b.event, b.reason) for b in result.blocking if isinstance(b, Untraced)] == [("tx1", "uncovered")]


def test_an_untraceable_sale_over_two_lots_takes_them_by_fifo_and_the_fee_last() -> None:
    # 900 sold, a 100 fee: L1's 300, then L2's 600 to the sale, L2's last 100 to the fee ($2), whose
    # basis joins L2's row: $12 + $2
    events: list[Event] = [
        Acquisition("L1", "w", date(2024, 1, 1), "buy", 300, D("3.00")),
        Acquisition("L2", "w", date(2024, 2, 1), "buy", 700, D("14.00")),
        wtx(
            Disposal("s", "w", DAY, AT, "sell", 900, D("90.00")),
            [Output(0, 900, PAY, event="s")],
            inputs=(Spent("b:0", 1_000, "w"),),
        ),
    ]
    result = run(events, wallets=WALLETS)
    assert [(a.lot, a.sats, a.basis, a.proceeds, a.carried_fee) for a in result.allocations] == [
        ("L1", 300, D("3.00"), D("30.00"), 0),
        ("L2", 600, D("14.00"), D("60.00"), 100),
    ]
    assert result.holdings == ()
