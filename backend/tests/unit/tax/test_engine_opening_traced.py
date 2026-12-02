"""A coin-traced wallet's 2025 opening allocation (ADR 0041 §5, ADR 0008 §6, ADR 0052; T-508, T-509): it
replaces the undrawn pool and every fragment on the wallet's coins that traces back to a pool draw or a
placeholder, keeps the fragments that trace back to a link, and fills the coins whose fragments it
replaced, oldest coin first, its lots oldest first. A shortfall is a placeholder; a surplus stays in the
pool. Hand-worked figures, synthetic outpoints."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from coinacct.tax.engine import (
    Acquisition,
    Coin,
    CoinLot,
    Disposal,
    Event,
    OpeningLot,
    OpeningMismatch,
    PoolLot,
    Received,
    Result,
    Spent,
    Transfer,
    UnknownBasis,
    Untraced,
    Wallet,
    WalletTx,
    run,
)
from coinacct.tax.tracing import Output
from tests.unit.tax.test_engine_opening import opening

D = Decimal
START = datetime(2025, 6, 1, tzinfo=UTC)  # after 2025-01-01: the 2024 receipts below draw from the pool
WALLETS = {"w": Wallet(START), "v": Wallet(START)}
PAY = b"\x00\x14pay"
CHANGE = b"\x00\x14chg"


def at(month: int, day: int) -> datetime:
    return datetime(2024, month, day, 12, tzinfo=UTC)


def received(id: str, outpoint: str, value: int, month: int, day: int) -> Received:
    return Received(id, "w", date(2024, month, day), at(month, day), outpoint, value)


# `w` before 2025: A1 (600 sats, $6) arrives linked to its coin k:0; A2 (1,000 sats, $20) arrives with no
# link, so it is in the pool until the received coin r:0 (700) draws 700 of it.
LINKED: list[Event] = [
    Acquisition("A1", "w", date(2024, 1, 1), "buy", 600, D("6.00"), coins=(Coin("k:0", 600, 600),)),
    received("rk", "k:0", 600, 1, 2),
    Acquisition("A2", "w", date(2024, 2, 1), "buy", 1_000, D("20.00")),
    received("r", "r:0", 700, 3, 1),
]
OLD = OpeningLot(500, D("9.00"), date(2022, 1, 1))
NEW = OpeningLot(500, D("8.00"), date(2023, 1, 1))


def coins(result: Result) -> set[tuple[str, str, int]]:
    return {(c.outpoint, c.lot, c.sats) for c in result.coins}


def test_linked_fragments_stay_and_the_drawn_ones_and_the_pool_are_replaced_adr0041() -> None:
    """Replaced: A2's 700 on r:0 and its 300 in the pool, with its $20. Kept: A1 on k:0. The lots fill
    r:0 (k:0 has no room), the older first: open@2 (2022) 500, then 200 of open@1 (2023); open@1's other
    300 take the replaced pool's place (the leftover warning)."""
    result = run([*LINKED, opening(NEW, OLD, account="w")], wallets=WALLETS)
    assert result.blocking == ()
    assert [(lot.id, lot.sats, lot.basis) for lot in result.replaced] == [("A2", 1_000, D("20.00"))]
    assert coins(result) == {("k:0", "A1", 600), ("r:0", "open@2", 500), ("r:0", "open@1", 200)}
    assert result.pool == (PoolLot("w", "open@1", 300),)
    assert {(lot.id, lot.sats) for lot in result.holdings} == {("A1", 600), ("open@1", 500), ("open@2", 500)}


def test_the_coins_room_the_allocation_doesn_t_fill_is_a_placeholder_t509() -> None:
    """300 sats for the 1,000 it replaces (r:0's 700 and the pool's 300): the other 700 are a placeholder
    of unknown basis, which blocks, 400 on r:0's room and 300 in the pool, as on the account path."""
    lot = OpeningLot(300, D("6.00"), date(2023, 1, 1))
    result = run([*LINKED, opening(lot, account="w")], wallets=WALLETS)
    assert result.blocking == (UnknownBasis("open@@placeholder"),)
    assert coins(result) == {("k:0", "A1", 600), ("r:0", "open@1", 300), ("r:0", "open@@placeholder", 400)}
    assert result.pool == (PoolLot("w", "open@@placeholder", 300),)
    assert [(p.id, p.sats, p.unknown_basis) for p in result.placeholders] == [
        ("open@@placeholder", 700, True)
    ]


def test_more_sats_than_it_can_replace_block_and_change_nothing() -> None:
    """1,000 sats can be replaced (A2's); 1,001 can't. The linked 600 are named."""
    lot = OpeningLot(1_001, D("20.00"), date(2023, 1, 1))
    result = run([*LINKED, opening(lot, account="w")], wallets=WALLETS)
    assert result.blocking == (OpeningMismatch("open", 1_000, 1_001, 600),)
    assert result.replaced == ()
    assert coins(result) == {("k:0", "A1", 600), ("r:0", "A2", 700)}


def test_a_wallet_whose_coins_all_trace_back_to_links_has_nothing_to_replace() -> None:
    events: list[Event] = LINKED[:2]
    result = run([*events, opening(OpeningLot(1, D("0.01"), date(2023, 1, 1)), account="w")], wallets=WALLETS)
    assert result.blocking == (OpeningMismatch("open", 0, 1, 600),)


def test_within_one_lot_the_linked_sats_are_spent_first() -> None:
    """A3 (1,000) arrives with 400 linked to m:0; a received coin r:0 (600) draws the other 600. A 2024
    spend of both coins pays 500 out and keeps 500 as change: A3's linked 400 go first, so the payment
    takes them and 100 drawn sats, and the change holds 500 drawn sats, all replaced. Spending the drawn
    sats first would have kept the linked 400 on the change."""
    spend = Disposal("s", "w", date(2024, 4, 1), at(4, 1), "spend", 500, D("5.00"))
    outs = (Output(0, 500, PAY, event="s"), Output(1, 500, CHANGE, account="w", kind="self_custody"))
    inputs = (Spent("m:0", 400, "w"), Spent("r:0", 600, "w"))
    events: list[Event] = [
        Acquisition("A3", "w", date(2024, 1, 1), "buy", 1_000, D("10.00"), coins=(Coin("m:0", 400, 400),)),
        received("rm", "m:0", 400, 1, 2),
        received("r", "r:0", 600, 3, 1),
        WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", inputs, outs, spend),
        opening(OpeningLot(500, D("5.00"), date(2023, 1, 1)), account="w"),
    ]
    result = run(events, wallets=WALLETS)
    assert result.blocking == ()
    assert [(lot.id, lot.sats, lot.basis) for lot in result.replaced] == [("A3", 500, D("5.00"))]
    assert coins(result) == {("tx:1", "open@1", 500)}


def test_coins_fill_in_chain_order_and_the_lots_oldest_first() -> None:
    """Two drawn coins, r:0 (700) then s:0 (300), and lots given newest first: the oldest (200, 2020)
    goes first onto r:0, then 500 of the newer; s:0 takes its last 100, and its other 200 are a
    placeholder."""
    events: list[Event] = [
        Acquisition("A2", "w", date(2024, 2, 1), "buy", 1_000, D("20.00")),
        received("r", "r:0", 700, 3, 1),
        received("s", "s:0", 300, 3, 2),
    ]
    newer, older = OpeningLot(600, D("6.00"), date(2022, 1, 1)), OpeningLot(200, D("2.00"), date(2020, 1, 1))
    result = run([*events, opening(newer, older, account="w")], wallets=WALLETS)
    assert result.blocking == (UnknownBasis("open@@placeholder"),)
    assert coins(result) == {
        ("r:0", "open@2", 200),
        ("r:0", "open@1", 500),
        ("s:0", "open@1", 100),
        ("s:0", "open@@placeholder", 200),
    }


def test_a_transfer_to_another_traced_wallet_carries_what_its_sats_trace_back_to() -> None:
    """r:0's drawn 700 of A2 go whole to wallet v in a 2024 self-transfer: v's coin holds them as a moved
    lot, still traced back to the pool, so v's allocation replaces them."""
    move = Transfer("m", "w", "v", date(2024, 4, 1), at(4, 1), "self_transfer", 700)
    outs = (Output(0, 700, PAY, account="v", event="m", kind="self_custody"),)
    events: list[Event] = [
        *LINKED[2:],
        WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", (Spent("r:0", 700, "w"),), outs, move),
        opening(OpeningLot(700, D("14.00"), date(2023, 1, 1)), account="v"),
    ]
    result = run(events, wallets=WALLETS)
    assert result.blocking == ()
    assert [(lot.id, lot.account, lot.sats) for lot in result.replaced] == [("A2@m", "v", 700)]
    assert CoinLot("tx:0", "open@1", 700) in result.coins


def test_the_replay_follows_a_traced_allocation() -> None:
    """The replay applies the allocation too, and holds what the real run holds after it, so it doesn't
    stop there (a difference in an account's sats would stop it)."""
    result = run([*LINKED, opening(NEW, OLD, account="w")], wallets=WALLETS)
    assert result.replay_stopped is None


def test_a_coin_fills_by_when_it_arrived_not_when_a_link_first_named_it() -> None:
    """a:0 is linked (100 of its 500) in January but arrives in March, after r:0 (300) in February, so
    r:0 fills first (the outpoints' order would put a:0 first). And the lots go by the date each reached
    the user: Y (2021) before X, a gift acquired in 2019 but received in 2022."""
    events: list[Event] = [
        Acquisition("A1", "w", date(2024, 1, 1), "buy", 100, D("1.00"), coins=(Coin("a:0", 100, 500),)),
        Acquisition("A2", "w", date(2024, 1, 5), "buy", 1_000, D("20.00")),
        received("r", "r:0", 300, 2, 1),
        received("a", "a:0", 500, 3, 1),
    ]
    y = OpeningLot(250, D("5.00"), date(2021, 1, 1))
    x = OpeningLot(250, D("5.00"), date(2019, 1, 1), received=date(2022, 1, 1))
    result = run([*events, opening(x, y, account="w")], wallets=WALLETS)
    assert coins(result) == {
        ("a:0", "A1", 100),
        ("r:0", "open@2", 250),
        ("r:0", "open@1", 50),
        ("a:0", "open@1", 200),
        ("a:0", "open@@placeholder", 200),
    }


def test_a_transactions_coins_fill_in_its_canonical_order_largest_first() -> None:
    """A 2024 consolidation of r:0 (700) into vout 0 (200) and vout 1 (500): vout 1 comes first in the
    canonical order (ADR 0041 §2.3), so 500 allocated sats fill it, and vout 0 is a placeholder."""
    outs = (
        Output(0, 200, CHANGE, account="w", kind="self_custody"),
        Output(1, 500, PAY, account="w", kind="self_custody"),
    )
    consolidate = WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", (Spent("r:0", 700, "w"),), outs)
    lot = OpeningLot(500, D("10.00"), date(2023, 1, 1))
    result = run([*LINKED, consolidate, opening(lot, account="w")], wallets=WALLETS)
    assert ("tx:1", "open@1", 500) in coins(result)
    assert ("tx:0", "open@@placeholder", 200) in coins(result)


def test_a_fragment_a_consolidations_fee_split_off_is_still_replaced() -> None:
    """r:0 (700 drawn of A2) is consolidated into 690 with a 10-sat fee. A2 is in the pool too (300), so
    the change fragment becomes a lot of its own, A2@t#0, with the fee's basis: 690 sats, $13.80 + $0.20.
    Still drawn, it is replaced with A2's 300 in the pool."""
    outs = (Output(0, 690, CHANGE, account="w", kind="self_custody"),)
    consolidate = WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", (Spent("r:0", 700, "w"),), outs)
    lot = OpeningLot(990, D("20.00"), date(2023, 1, 1))
    result = run([*LINKED, consolidate, opening(lot, account="w")], wallets=WALLETS)
    assert result.blocking == ()
    assert [(lot.id, lot.sats, lot.basis) for lot in result.replaced] == [
        ("A2", 300, D("6.00")),
        ("A2@t#0", 690, D("14.00")),
    ]
    assert coins(result) == {("k:0", "A1", 600), ("tx:0", "open@1", 690)}


def test_a_received_coins_placeholder_is_replaced_too() -> None:
    """An empty pool: r:0's 700 are a placeholder of unknown basis, which the allocation replaces."""
    events: list[Event] = [*LINKED[:2], received("r", "r:0", 700, 3, 1)]
    result = run(
        [*events, opening(OpeningLot(700, D("7.00"), date(2023, 1, 1)), account="w")], wallets=WALLETS
    )
    assert [(lot.id, lot.sats) for lot in result.replaced] == [("r@@placeholder", 700)]
    assert UnknownBasis("r@@placeholder") in result.blocking  # a replaced unknown basis still blocks
    assert coins(result) == {("k:0", "A1", 600), ("r:0", "open@1", 700)}


def test_a_wallet_that_stopped_being_traced_takes_the_whole_account_allocation() -> None:
    """A self-transfer into `w` from an account that isn't coin-traced: `w`'s coins no longer match its
    lots (ADR 0041 §3), so the allocation replaces every lot it holds, the linked A1 included."""
    events: list[Event] = [
        *LINKED,
        Acquisition("X", "x", date(2024, 4, 1), "buy", 100, D("1.00")),
        Transfer("m", "x", "w", date(2024, 5, 1), at(5, 1), "self_transfer", 100),
        opening(OpeningLot(1_700, D("27.00"), date(2023, 1, 1)), account="w"),
    ]
    result = run(events, wallets=WALLETS)
    assert [lot.id for lot in result.replaced] == ["A1", "A2", "X@m"]


def test_a_linked_lot_a_transaction_passes_on_is_still_kept() -> None:
    """k:0 (A1's linked 600) is consolidated into tx:0: A1 still traces back to its link there."""
    outs = (Output(0, 600, CHANGE, account="w", kind="self_custody"),)
    consolidate = WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", (Spent("k:0", 600, "w"),), outs)
    result = run([*LINKED, consolidate, opening(NEW, OLD, account="w")], wallets=WALLETS)
    assert ("tx:0", "A1", 600) in coins(result)
    assert [lot.id for lot in result.replaced] == ["A2"]


def test_the_fee_takes_a_lots_linked_sats_before_the_change_does() -> None:
    """A3: 400 linked on m:0, 600 drawn onto r:0. Both consolidate into 900 with a 100-sat fee, which
    comes before the change (ADR 0041 §2.2): it takes 100 linked sats, and the change keeps 300 linked
    and 600 drawn. The allocation replaces those 600."""
    outs = (Output(0, 900, CHANGE, account="w", kind="self_custody"),)
    inputs = (Spent("m:0", 400, "w"), Spent("r:0", 600, "w"))
    events: list[Event] = [
        Acquisition("A3", "w", date(2024, 1, 1), "buy", 1_000, D("10.00"), coins=(Coin("m:0", 400, 400),)),
        received("rm", "m:0", 400, 1, 2),
        received("r", "r:0", 600, 3, 1),
        WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", inputs, outs),
        opening(OpeningLot(600, D("6.00"), date(2023, 1, 1)), account="w"),
    ]
    result = run(events, wallets=WALLETS)
    assert [(lot.id, lot.sats) for lot in result.replaced] == [("A3", 600)]
    assert coins(result) == {("tx:0", "A3", 300), ("tx:0", "open@1", 600)}


def test_a_transactions_coins_come_after_the_coins_received_before_it() -> None:
    """q:1 arrives second in its transaction (rank 1), then a consolidation makes tx:0 (rank 0): q:1
    still comes first, by the transaction it arrived in."""
    outs = (Output(0, 700, CHANGE, account="w", kind="self_custody"),)
    events: list[Event] = [
        Acquisition("A2", "w", date(2024, 2, 1), "buy", 1_000, D("20.00")),
        received("r", "r:0", 700, 3, 1),
        Received("q", "w", date(2024, 3, 2), at(3, 2), "q:1", 300, None, 1),
        WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", (Spent("r:0", 700, "w"),), outs),
    ]
    result = run(
        [*events, opening(OpeningLot(300, D("6.00"), date(2023, 1, 1)), account="w")], wallets=WALLETS
    )
    assert ("q:1", "open@1", 300) in coins(result)
    assert ("tx:0", "open@@placeholder", 700) in coins(result)


def test_a_coin_spent_after_the_allocation_carries_its_allocated_lots() -> None:
    """In February 2025, r:0 (now holding the allocated lots) is consolidated: its new coin holds them."""
    outs = (Output(0, 700, CHANGE, account="w", kind="self_custody"),)
    later = WalletTx(
        "t",
        "w",
        date(2025, 2, 1),
        datetime(2025, 2, 1, 12, tzinfo=UTC),
        "tx",
        (Spent("r:0", 700, "w"),),
        outs,
    )
    result = run([*LINKED, opening(NEW, OLD, account="w"), later], wallets=WALLETS)
    assert result.blocking == ()
    assert coins(result) == {("k:0", "A1", 600), ("tx:0", "open@2", 500), ("tx:0", "open@1", 200)}


def test_a_coin_no_fragment_was_replaced_on_keeps_its_uncovered_room() -> None:
    """With the tracking start on 2024-03-15, u:0 (received after it, unlinked) blocks and holds no lots.
    The allocation fills only r:0, whose drawn fragment it replaced; u:0's room stays uncovered."""
    wallets = {"w": Wallet(datetime(2024, 3, 15, tzinfo=UTC))}
    events: list[Event] = [*LINKED, received("u", "u:0", 200, 4, 1)]
    result = run(
        [*events, opening(OpeningLot(1_000, D("20.00"), date(2023, 1, 1)), account="w")], wallets=wallets
    )
    assert [(b.event, b.reason) for b in result.blocking if isinstance(b, Untraced)] == [
        ("u", "unrecorded_receipt")
    ]
    assert coins(result) == {("k:0", "A1", 600), ("r:0", "open@1", 700)}
    assert result.pool == (PoolLot("w", "open@1", 300),)


def test_identical_outputs_that_would_get_different_allocated_lots_block() -> None:
    """A 2024 consolidation of r:0 (700 drawn) into two identical outputs of 350: tracing gives them the
    same lots. The allocation would fill one with open@1 and the other with open@2, by position alone
    (ADR 0041 §2.3, §3): it blocks."""
    outs = tuple(Output(v, 350, CHANGE, account="w", kind="self_custody") for v in (0, 1))
    consolidate = WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", (Spent("r:0", 700, "w"),), outs)
    lots = (OpeningLot(350, D("7.00"), date(2022, 1, 1)), OpeningLot(350, D("7.00"), date(2023, 1, 1)))
    result = run([*LINKED, consolidate, opening(*lots, account="w")], wallets=WALLETS)
    assert [(b.event, b.reason) for b in result.blocking if isinstance(b, Untraced)] == [
        ("open", "opening_identical_outputs")
    ]


def test_identical_outputs_holding_only_linked_lots_don_t_block() -> None:
    """k:0 (A1's linked 600) is consolidated into two identical outputs of 300: the allocation replaces
    nothing on them and fills r:0 only (its other 300 take the pool's place), so nothing tells them
    apart."""
    outs = tuple(Output(v, 300, CHANGE, account="w", kind="self_custody") for v in (0, 1))
    consolidate = WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", (Spent("k:0", 600, "w"),), outs)
    lot = OpeningLot(1_000, D("14.00"), date(2023, 1, 1))
    result = run([*LINKED, consolidate, opening(lot, account="w")], wallets=WALLETS)
    assert result.blocking == ()
    assert coins(result) == {("tx:0", "A1", 300), ("tx:1", "A1", 300), ("r:0", "open@1", 700)}


def test_every_group_of_identical_outputs_an_allocation_would_split_is_named() -> None:
    """Two pairs of identical outputs (200 and 150): three lots fill them so that each pair's outputs
    get different lots, and the block names all four."""
    outs = (
        *(Output(v, 200, CHANGE, account="w", kind="self_custody") for v in (0, 1)),
        *(Output(v, 150, PAY, account="w", kind="self_custody") for v in (2, 3)),
    )
    consolidate = WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", (Spent("r:0", 700, "w"),), outs)
    lots = (
        OpeningLot(250, D("1.00"), date(2021, 1, 1)),
        OpeningLot(225, D("1.00"), date(2022, 1, 1)),
        OpeningLot(225, D("1.00"), date(2023, 1, 1)),
    )
    result = run([*LINKED, consolidate, opening(*lots, account="w")], wallets=WALLETS)
    (block,) = [b for b in result.blocking if isinstance(b, Untraced)]
    assert (block.event, block.reason) == ("open", "opening_identical_outputs")
    assert block.detail == "outputs tx:0, tx:1, tx:2, tx:3 would get different lots from it"
    assert block.outputs == ("tx:0", "tx:1", "tx:2", "tx:3")


def test_identical_outputs_a_lots_linked_and_drawn_sats_split_block_until_the_links_change() -> None:
    """A3: 350 linked on m:0, 350 drawn onto r:0, consolidated into two identical outputs of 350. Tracing
    gives both A3, but linked first (ADR 0052) puts the linked 350 on tx:0 and the drawn 350 on tx:1, by
    position alone. The allocation replaces tx:1's and keeps tx:0's, so the two differ: it blocks."""
    outs = tuple(Output(v, 350, CHANGE, account="w", kind="self_custody") for v in (0, 1))
    inputs = (Spent("m:0", 350, "w"), Spent("r:0", 350, "w"))
    events: list[Event] = [
        Acquisition("A3", "w", date(2024, 1, 1), "buy", 700, D("7.00"), coins=(Coin("m:0", 350, 350),)),
        received("rm", "m:0", 350, 1, 2),
        received("r", "r:0", 350, 3, 1),
        WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", inputs, outs),
        opening(OpeningLot(350, D("3.50"), date(2023, 1, 1)), account="w"),
    ]
    result = run(events, wallets=WALLETS)
    assert coins(result) == {("tx:0", "A3", 350), ("tx:1", "open@1", 350)}
    (block,) = [b for b in result.blocking if isinstance(b, Untraced)]
    assert (block.reason, block.detail) == (
        "opening_identical_outputs",
        "outputs tx:0, tx:1 would get different lots from it",
    )


def test_a_self_transfer_of_a_partly_linked_lot_keeps_its_linked_part_in_the_other_wallet() -> None:
    """A3: 400 linked on m:0, 600 drawn onto r:0. Both move whole to wallet v (one output of 1,000): the
    moved lot A3@m carries 400 linked and 600 drawn, so v's allocation replaces 600 and keeps 400."""
    move = Transfer("m", "w", "v", date(2024, 4, 1), at(4, 1), "self_transfer", 1_000)
    outs = (Output(0, 1_000, PAY, account="v", event="m", kind="self_custody"),)
    inputs = (Spent("m:0", 400, "w"), Spent("r:0", 600, "w"))
    events: list[Event] = [
        Acquisition("A3", "w", date(2024, 1, 1), "buy", 1_000, D("10.00"), coins=(Coin("m:0", 400, 400),)),
        received("rm", "m:0", 400, 1, 2),
        received("r", "r:0", 600, 3, 1),
        WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", inputs, outs, move),
        opening(OpeningLot(600, D("6.00"), date(2023, 1, 1)), account="v"),
    ]
    result = run(events, wallets=WALLETS)
    assert result.blocking == ()
    assert [(lot.id, lot.sats) for lot in result.replaced] == [("A3@m", 600)]
    assert coins(result) == {("tx:0", "A3@m", 400), ("tx:0", "open@1", 600)}


def test_twins_a_transfer_split_one_lot_across_don_t_block_an_allocation_that_leaves_them_alone() -> None:
    """k:0 (A1's linked 600) moves whole to v as two identical outputs of 300 with no fee: they hold
    A1@m#0 and A1@m#1, the same lot under two names. v's allocation fills only its drawn coin s:0, so
    nothing tells the twins apart: no block."""
    move = Transfer("m", "w", "v", date(2024, 4, 1), at(4, 1), "self_transfer", 600)
    outs = tuple(Output(v, 300, PAY, account="v", event="m", kind="self_custody") for v in (0, 1))
    events: list[Event] = [
        *LINKED[:2],
        WalletTx("t", "w", date(2024, 4, 1), at(4, 1), "tx", (Spent("k:0", 600, "w"),), outs, move),
        Acquisition("B", "v", date(2024, 5, 1), "buy", 100, D("1.00")),
        Received("s", "v", date(2024, 6, 1), at(6, 1), "s:0", 100),
        opening(OpeningLot(100, D("1.00"), date(2023, 1, 1)), account="v"),
    ]
    result = run(events, wallets=WALLETS)
    assert result.blocking == ()
    assert coins(result) == {("tx:0", "A1@m#0", 300), ("tx:1", "A1@m#1", 300), ("s:0", "open@1", 100)}


def _split_twins_then(*later: Event) -> list[Event]:
    """A3: 350 linked on m:0, 350 drawn onto r:0, consolidated into two identical outputs of 350: linked
    first (ADR 0052) puts the linked 350 on tx:0 and the drawn 350 on tx:1, by position alone."""
    outs = tuple(Output(v, 350, CHANGE, account="w", kind="self_custody") for v in (0, 1))
    return [
        Acquisition("A3", "w", date(2024, 1, 1), "buy", 700, D("7.00"), coins=(Coin("m:0", 350, 350),)),
        received("rm", "m:0", 350, 1, 2),
        received("r", "r:0", 350, 3, 1),
        WalletTx(
            "t", "w", date(2024, 4, 1), at(4, 1), "tx", (Spent("m:0", 350, "w"), Spent("r:0", 350, "w")), outs
        ),
        *later,
    ]


def test_a_split_twin_s_survivor_still_blocks_after_the_other_is_spent() -> None:
    """tx:0 (the linked twin) moves on alone to u:0 before 2025. Had the outputs' order put the linked sats
    on tx:1, the allocation would replace u:0's sats and keep tx:1's: the survivors' treatment depends on
    position, so it blocks, naming the original twins."""
    move = WalletTx(
        "u",
        "w",
        date(2024, 5, 1),
        at(5, 1),
        "u",
        (Spent("tx:0", 350, "w"),),
        (Output(0, 350, CHANGE, account="w", kind="self_custody"),),
    )
    events = _split_twins_then(move, opening(OpeningLot(350, D("3.50"), date(2023, 1, 1)), account="w"))
    result = run(events, wallets=WALLETS)
    (block,) = [b for b in result.blocking if isinstance(b, Untraced)]
    assert (block.reason, block.outputs) == ("opening_identical_outputs", ("tx:0", "tx:1"))


def test_spending_both_split_twins_at_once_ends_their_dependence_on_position() -> None:
    """tx:0 and tx:1 move together to u:0: whichever held the linked sats, u:0 holds them both."""
    both = (Spent("tx:0", 350, "w"), Spent("tx:1", 350, "w"))
    move = WalletTx(
        "u",
        "w",
        date(2024, 5, 1),
        at(5, 1),
        "u",
        both,
        (Output(0, 700, CHANGE, account="w", kind="self_custody"),),
    )
    events = _split_twins_then(move, opening(OpeningLot(350, D("3.50"), date(2023, 1, 1)), account="w"))
    result = run(events, wallets=WALLETS)
    assert result.blocking == ()
    assert coins(result) == {("u:0", "A3", 350), ("u:0", "open@1", 350)}


def test_coins_from_split_twins_that_each_moved_on_alone_still_block() -> None:
    """tx:0 moves on to u:0 and tx:1 to x:0, apart: the wallet holds neither twin, but which of u:0 and x:0
    holds the linked sats still depends on the twins' order, so the allocation blocks."""

    def move(name: str, spent: str) -> WalletTx:
        out = (Output(0, 350, CHANGE, account="w", kind="self_custody"),)
        return WalletTx(name, "w", date(2024, 5, 1), at(5, 1), name, (Spent(spent, 350, "w"),), out)

    events = _split_twins_then(
        move("u", "tx:0"),
        move("x", "tx:1"),
        opening(OpeningLot(350, D("3.50"), date(2023, 1, 1)), account="w"),
    )
    result = run(events, wallets=WALLETS)
    (block,) = [b for b in result.blocking if isinstance(b, Untraced)]
    assert (block.reason, block.outputs) == ("opening_identical_outputs", ("tx:0", "tx:1"))


def test_replaced_pool_sats_it_doesn_t_re_allocate_are_a_placeholder_not_dropped_t509() -> None:
    """A2: 700 drawn onto r:0 and 300 in the pool, $20. 700 sats at $20 fill r:0 exactly: the pool's 300
    don't leave the records with their $6 moved onto r:0 unflagged. They are a placeholder of unknown
    basis, which blocks, as an account's shortfall does (ADR 0008 §6)."""
    lot = OpeningLot(700, D("20.00"), date(2023, 1, 1))
    result = run([*LINKED, opening(lot, account="w")], wallets=WALLETS)
    assert result.blocking == (UnknownBasis("open@@placeholder"),)
    assert coins(result) == {("k:0", "A1", 600), ("r:0", "open@1", 700)}
    assert result.pool == (PoolLot("w", "open@@placeholder", 300),)
