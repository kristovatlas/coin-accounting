"""Coin-traced wallets (ADR 0041 §1-§4, ADR 0043): the pool's order, received coins' draws and
placeholders, split-off fragments and a traced transfer's fee basis. Hand-worked figures."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from coinacct.tax.engine import (
    ZERO,
    Acquisition,
    Coin,
    CoinLot,
    Disposal,
    Drawn,
    Event,
    Lot,
    MissingLots,
    OpeningAllocation,
    OpeningLot,
    PoolLot,
    Received,
    Spent,
    Transfer,
    Wallet,
    WalletTx,
    run,
)
from coinacct.tax.tracing import Output

D = Decimal
BTC = 100_000_000
PAY = b"\x00\x14pay"
CHANGE = b"\x00\x14chg"
DEST = b"\x00\x14dst"
START = datetime(2025, 1, 1, tzinfo=UTC)  # the tracking start: every 2024 receipt draws on the pool
WALLETS = {"w": Wallet(START), "v": Wallet(START)}


def at(on: date, hour: int = 12) -> datetime:
    return datetime(on.year, on.month, on.day, hour, tzinfo=UTC)


def buy(id: str, account: str, on: date, sats: int, basis: str, *coins: Coin) -> Acquisition:
    return Acquisition(id, account, on, "buy", sats, D(basis), coins=coins)


def withdraw(id: str, account: str, to: str, on: date, sats: int) -> Transfer:
    return Transfer(id, account, to, on, at(on), "withdrawal", sats)


def received(id: str, on: date, outpoint: str, value: int) -> Received:
    return Received(id, "w", on, at(on, 6), outpoint, value)


def wtx(
    id: str, txid: str, inputs: list[Spent], outputs: list[Output], leaving: Disposal | Transfer
) -> WalletTx:
    """A wallet transaction with its leaving event's account, date and moment."""
    return WalletTx(id, leaving.account, leaving.on, leaving.at, txid, tuple(inputs), tuple(outputs), leaving)


def test_the_pool_is_oldest_first_by_the_purchase_event_of_a_lot_moved_twice() -> None:
    # Two pool lots reached the user on the same day: `a`, moved x -> y -> w (lot a@t1@t2), and `a b`
    # (an event id may hold a space). Oldest first is by date, then the event id the lot came from
    # (ADR 0041 §2.1): `a` before `a b`, so the received coin draws on a@t1@t2.
    day = date(2024, 2, 1)
    events: list[Event] = [
        buy("a", "x", day, 1_000, "10.00"),
        buy("a b", "w", day, 1_000, "20.00"),
        withdraw("t1", "x", "y", date(2024, 3, 1), 1_000),
        withdraw("t2", "y", "w", date(2024, 4, 1), 1_000),
        received("r", date(2024, 5, 1), "c9:0", 300),
    ]
    result = run(events, wallets=WALLETS)
    assert result.draws == (Drawn("r", "c9:0", "a@t1@t2", 300),)
    assert result.pool == (PoolLot("w", "a@t1@t2", 700), PoolLot("w", "a b", 1_000))


def test_the_pool_is_oldest_first_by_date_not_by_lot_id() -> None:
    events: list[Event] = [
        buy("z", "w", date(2024, 1, 1), 1_000, "10.00"),
        buy("a", "w", date(2024, 2, 1), 1_000, "20.00"),
        received("r", date(2024, 5, 1), "c9:0", 300),
    ]
    result = run(events, wallets=WALLETS)
    assert result.draws == (Drawn("r", "c9:0", "z", 300),)
    assert result.pool == (PoolLot("w", "z", 700), PoolLot("w", "a", 1_000))


def test_a_lot_on_two_coins_has_only_the_rest_in_the_pool() -> None:
    lot = buy("L", "w", date(2024, 1, 1), 1_000, "10.00", Coin("c1:0", 400, 400), Coin("c1:1", 400, 400))
    result = run([lot], wallets=WALLETS)
    assert result.pool == (PoolLot("w", "L", 200),)


def test_a_received_coin_one_sat_short_of_its_links_draws_that_sat_from_the_pool() -> None:
    # L's links put 99 sats on r1:0, worth 100: the received coin draws the missing sat from the pool,
    # from L itself, so the coin holds 100 sats of L.
    lot = buy("L", "w", date(2024, 1, 1), 1_000, "10.00", Coin("r1:0", 99, 100))
    result = run([lot, received("r", date(2024, 5, 1), "r1:0", 100)], wallets=WALLETS)
    assert result.draws == (Drawn("r", "r1:0", "L", 1),)
    assert result.coins == (CoinLot("r1:0", "L", 100),)
    assert result.pool == (PoolLot("w", "L", 900),)


def test_a_received_coin_with_an_empty_pool_is_a_placeholder_of_the_wallet_t509() -> None:
    on = date(2024, 5, 1)
    result = run([received("r", on, "r2:0", 500)], wallets=WALLETS)
    placeholder = Lot("r@@placeholder", "w", on, 500, ZERO, False, None, None, True)
    assert result.placeholders == (placeholder,)
    assert result.holdings == (placeholder,)


# A received coin's placeholder (50,000 sats) deposited to the exchange account y: 49,000 arrive, the fee
# is 1,000 sats of the same lot.
DEPOSITED: list[Event] = [
    received("r", date(2024, 5, 1), "r2:0", 50_000),
    wtx(
        "tx1",
        "t1",
        [Spent("r2:0", 50_000, "w")],
        [Output(0, 49_000, DEST, account="y", kind="custodial", event="d")],
        Transfer("d", "w", "y", date(2024, 6, 1), at(date(2024, 6, 1)), "deposit", 50_000, 1_000),
    ),
]


def test_a_deposited_placeholder_is_still_not_a_lot_the_user_recorded_adr0009() -> None:
    events: list[Event] = [
        *DEPOSITED,
        Disposal("s", "y", date(2024, 7, 1), at(date(2024, 7, 1)), "sell", 49_000, D("30.00")),
        withdraw("t3", "y", "q", date(2024, 8, 1), 100),
    ]
    result = run(events, wallets=WALLETS)
    assert [(lot.id, lot.account, lot.sats) for lot in result.created] == [("t3@@unrecorded", "y", 100)]
    assert not any(isinstance(b, MissingLots) for b in result.blocking)


def test_allocating_a_deposited_placeholders_sats_by_its_date_differs_in_nothing() -> None:
    # y's opening allocation gives the placeholder's sats its own date: a plain lot's group, so the
    # allocation matches what it replaced (its unknown basis compares by sats only).
    opening = OpeningAllocation(
        "open",
        "y",
        date(2025, 1, 1),
        (OpeningLot(49_000, D("1.00"), date(2024, 5, 1)),),
        datetime(2024, 12, 20, tzinfo=UTC),
        "the actual unit method",
    )
    result = run([*DEPOSITED, opening], wallets=WALLETS)
    assert [lot.id for lot in result.replaced] == ["r@@placeholder@d"]
    assert result.opening_differs == ()


# A withdrawal into w, linked to two outputs (500 and 490 sats), with a 10-sat fee: the fee's basis goes
# onto the first output's fragment, which becomes a lot of its own (L@t#0), as the lot is on t:1 too.
def withdrawn(source: list[Event]) -> list[Event]:
    return [
        *source,
        Transfer(
            "t",
            "x",
            "w",
            date(2024, 3, 1),
            at(date(2024, 3, 1)),
            "withdrawal",
            1_000,
            10,
            coins=(Coin("t:0", 500, 500), Coin("t:1", 490, 490)),
        ),
    ]


def gift(fmv: str) -> Acquisition:
    return Acquisition(
        "G", "x", date(2024, 1, 1), "gift_in", 1_000, D("10.00"), fmv=D(fmv), donor_acquired=date(2020, 1, 1)
    )


def test_a_split_off_fragment_of_a_gift_keeps_its_loss_basis() -> None:
    # G: $10.00 donor basis, $6.00 FMV at the gift. 990 sats arrive ($9.90, loss $5.94); the fee's 10
    # sats ($0.10, loss $0.06) join the 500-sat fragment on t:0 ($5.00, loss $3.00).
    result = run(withdrawn([gift("6.00")]), wallets=WALLETS)
    held = {lot.id: (lot.sats, lot.basis, lot.loss_basis) for lot in result.holdings}
    assert held == {
        "G@t#0": (500, D("5.10"), D("3.06")),
        "G@t": (490, D("4.90"), D("2.94")),
    }


def test_a_split_off_fragment_of_a_gift_is_sold_on_the_donors_basis() -> None:
    # FMV above the donor's basis: no loss basis, but the gain basis is still the donor's ("donor")
    on = date(2024, 4, 1)
    sale = wtx(
        "tx2",
        "t2",
        [Spent("t:0", 500, "w")],
        [Output(0, 490, PAY, event="s")],
        Disposal("s", "w", on, at(on), "sell", 490, D("50.00")),
    )
    result = run([*withdrawn([gift("12.00")]), sale], wallets=WALLETS)
    assert [(a.lot, a.sats, a.basis, a.rule) for a in result.allocations] == [
        ("G@t#0", 490, D("5.10"), "donor")
    ]


def test_a_split_off_fragment_of_a_created_lot_is_still_not_one_the_user_recorded() -> None:
    # x has no lots: the withdrawal creates one (ADR 0009). Its fragment on t:0 is deposited to y; y
    # holds nothing the user recorded, so a withdrawal from it with nothing left creates a lot too.
    on = date(2024, 4, 1)
    deposit = wtx(
        "tx2",
        "t2",
        [Spent("t:0", 500, "w")],
        [Output(0, 490, DEST, account="y", kind="custodial", event="d")],
        Transfer("d", "w", "y", on, at(on), "deposit", 500, 10),
    )
    events: list[Event] = [
        *withdrawn([]),
        deposit,
        Disposal("s", "y", date(2024, 5, 1), at(date(2024, 5, 1)), "sell", 490, D("30.00")),
        withdraw("t3", "y", "q", date(2024, 6, 1), 100),
    ]
    result = run(events, wallets=WALLETS)
    assert [lot.id for lot in result.created] == ["t@@unrecorded", "t3@@unrecorded"]
    assert not any(isinstance(b, MissingLots) for b in result.blocking)


def test_a_traced_transfer_of_a_gift_carries_the_fees_loss_basis_on_the_loss_side() -> None:
    # G: 1 BTC, $30,000 donor basis, $20,000 FMV at the gift. 0.5 BTC moves to v ($15,000, loss
    # $10,000); the fee's 10,000 sats of G add $3.00 to its gain basis and $2.00 to its loss basis.
    on = date(2024, 3, 1)
    events: list[Event] = [
        Acquisition(
            "G",
            "w",
            date(2024, 1, 1),
            "gift_in",
            BTC,
            D("30000.00"),
            fmv=D("20000.00"),
            donor_acquired=date(2020, 1, 1),
            coins=(Coin("c0:0", BTC, BTC),),
        ),
        wtx(
            "tx1",
            "t1",
            [Spent("c0:0", BTC, "w")],
            [
                Output(0, BTC // 2, DEST, account="v", kind="self_custody", event="x"),
                Output(1, 49_990_000, CHANGE, account="w", kind="self_custody"),
            ],
            Transfer("x", "w", "v", on, at(on), "self_transfer", BTC // 2 + 10_000, 10_000),
        ),
    ]
    result = run(events, wallets=WALLETS)
    held = {lot.id: (lot.sats, lot.basis, lot.loss_basis) for lot in result.holdings}
    assert held["G@x"] == (BTC // 2, D("15003.00"), D("10002.00"))
