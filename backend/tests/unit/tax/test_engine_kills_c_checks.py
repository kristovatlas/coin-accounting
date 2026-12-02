"""The engine's input checks (`run`, `_check_common`, `_check_sats`, `_checked_moment`, `_checked_opening`,
`_checked_transfer`, the wallet transaction checks): what each accepts at its bounds, and the exact
message the user sees for what it refuses. Synthetic figures."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from coinacct.domain.chain import MAX_SATS
from coinacct.tax.engine import (
    GENESIS,
    Acquisition,
    Coin,
    Disposal,
    EngineError,
    Event,
    OpeningAllocation,
    OpeningLot,
    Spent,
    Transfer,
    Wallet,
    WalletTx,
    run,
)
from coinacct.tax.tracing import Output

D = Decimal
BTC = 100_000_000
DAY = date(2025, 3, 1)
AT = datetime(2025, 3, 1, 12, tzinfo=UTC)
WALLETS = {"w": Wallet(datetime(2025, 1, 1, tzinfo=UTC)), "v": Wallet(datetime(2025, 1, 1, tzinfo=UTC))}
LINKED: Event = Acquisition(
    "L1", "w", date(2024, 1, 1), "buy", BTC, D("10000.00"), coins=(Coin("c0:0", BTC, BTC),)
)


def raises(message: str) -> Any:
    """The whole message, escaped: a check names what it refuses exactly."""
    return pytest.raises(EngineError, match=f"^{re.escape(message)}$")


def sale(**kw: Any) -> Disposal:
    return Disposal(
        kw.pop("id", "s1"),
        kw.pop("account", "x"),
        DAY,
        kw.pop("at", AT),
        "sell",
        kw.pop("sats", 100),
        D("5.00"),
        **kw,
    )


def wtx(leaving: Disposal | Transfer | None, outputs: Any, **kw: Any) -> WalletTx:
    return WalletTx(
        kw.pop("id", "tx1"),
        "w",
        DAY,
        AT,
        "t1",
        kw.pop("inputs", (Spent("c0:0", BTC, "w"),)),
        outputs,
        leaving,
    )


# run(): the wallets map


def test_wallets_that_arent_a_mapping_are_refused_by_name() -> None:
    with raises("wallets maps account names to Wallets"):
        run([], wallets=[("w", Wallet(None))])  # type: ignore[arg-type]


def test_a_wallets_entry_that_isnt_a_wallet_is_refused_by_name() -> None:
    with raises("wallets maps account names to Wallets"):
        run([], wallets={"w": object()})  # type: ignore[dict-item]


# _check_common and _check_sats


def test_something_that_isnt_an_event_is_refused_naming_the_event_kinds() -> None:
    with raises("an event is an Acquisition, a Disposal, a Transfer, a WalletTx, a Received or an opening"):
        run([object()])  # type: ignore[list-item]


def test_an_event_without_an_id_is_refused() -> None:
    with raises("an event names its id and its account"):
        run([Acquisition("", "x", DAY, "buy", 100, D("1.00"))])


@pytest.mark.parametrize("bad_id", ["a@b", "a#b"])
def test_an_id_with_a_lot_id_separator_is_refused_naming_both(bad_id: str) -> None:
    with raises(f"event {bad_id!r}: an id can't contain @ or #"):
        run([Acquisition(bad_id, "x", DAY, "buy", 100, D("1.00"))])


def test_an_events_sats_are_checked_in_its_name() -> None:
    with raises("event 'b': sats must be a positive whole number no larger than the supply"):
        run([Acquisition("b", "x", DAY, "buy", 0, D("1.00"))])


def test_the_whole_supply_in_one_lot_is_accepted() -> None:
    result = run([Acquisition("b", "x", DAY, "buy", MAX_SATS, D("1.00"))])
    assert [(lot.id, lot.sats) for lot in result.holdings] == [("b", MAX_SATS)]


# _checked_moment


def test_a_naive_moment_is_refused_in_the_events_name() -> None:
    with raises("event 's1': its moment must be a timezone-aware UTC datetime"):
        run([sale(at=datetime(2025, 3, 1, 12))])


def test_a_recorded_time_equal_to_the_moment_is_accepted() -> None:
    # ADR 0046 §2: the recorded time is never after the moment; equal is fine
    result = run([Acquisition("b", "x", date(2024, 1, 1), "buy", 100, D("1.00")), sale(raw_at=AT)])
    assert [(a.disposal, a.lot, a.sats) for a in result.allocations] == [("s1", "b", 100)]


# _checked_transfer and the created lot's basis (_unrecorded)


def test_unrecorded_sats_may_date_from_the_genesis_block() -> None:
    wd = Transfer(
        "wd", "e", "y", DAY, AT, "withdrawal", 100, missing_basis=D("1.00"), missing_acquired=GENESIS
    )
    result = run([wd])
    assert [(lot.id, lot.acquired, lot.basis) for lot in result.created] == [
        ("wd@@unrecorded", GENESIS, D("1.00"))
    ]


def test_an_unrecorded_basis_that_isnt_cents_is_refused_in_the_withdrawals_name() -> None:
    wd = Transfer("wd", "e", "y", DAY, AT, "withdrawal", 100, missing_basis=D("1.001"), missing_acquired=DAY)
    with raises("event 'wd': a USD amount has at most two fractional digits"):
        run([wd])


def test_a_wallets_transfer_to_an_unnamed_account_is_refused() -> None:
    # without chain places, `_touched` doesn't read the wallet transaction: `_checked_transfer` refuses it
    st = Transfer("st", "w", "", DAY, AT, "self_transfer", BTC - 1_000, fee_sats=1_000)
    outputs = (Output(0, BTC - 1_000, b"\x00\x14dst", account="v", event="st", kind="self_custody"),)
    with raises("transfer 'st': it moves coins to another account"):
        run([LINKED, wtx(st, outputs)], wallets=WALLETS)


# the wallet transaction checks (_check_shape, _checked_wallet_tx, _checked_event)


def test_a_wallet_tx_whose_outputs_arent_a_tuple_is_refused() -> None:
    with raises("wallet tx 'tx1': its inputs and outputs are tuples, with at least one input"):
        run([LINKED, wtx(None, None)], wallets=WALLETS)


@pytest.mark.parametrize("value", [-1, MAX_SATS + 1])
def test_an_inputs_value_out_of_range_is_refused_in_the_wallet_txs_name(value: int) -> None:
    outputs = (Output(0, 1_000, b"\x00\x14chg", account="w", kind="self_custody"),)
    with raises("wallet tx 'tx1': sats must be a positive whole number no larger than the supply"):
        run([LINKED, wtx(None, outputs, inputs=(Spent("c0:0", value, "w"),))], wallets=WALLETS)


def test_a_bad_output_is_refused_in_the_transactions_txid() -> None:
    outputs = (Output(0, 1_000, "chg", account="w", kind="self_custody"),)  # type: ignore[arg-type]
    with raises("tx t1: an output's script must be bytes"):
        run([LINKED, wtx(None, outputs)], wallets=WALLETS)


def test_a_wallets_deposit_into_another_wallet_is_refused() -> None:
    dep = Transfer("dep", "w", "v", DAY, AT, "deposit", BTC - 1_000, fee_sats=1_000)
    outputs = (Output(0, BTC - 1_000, b"\x00\x14dst", account="v", event="dep", kind="self_custody"),)
    with raises("wallet tx 'tx1': a deposit goes to an exchange account, not a wallet"):
        run([LINKED, wtx(dep, outputs)], wallets=WALLETS)


def test_a_further_leaving_event_that_isnt_one_is_refused() -> None:
    pay = Disposal("d1", "w", DAY, AT, "spend", BTC - 1_000, D("50000.00"))
    outputs = (Output(0, BTC - 1_000, b"\x00\x14pay", event="d1"),)
    tx = WalletTx("tx1", "w", DAY, AT, "t1", (Spent("c0:0", BTC, "w"),), outputs, pay, (None,))  # type: ignore[arg-type]
    with raises("wallet tx 'tx1': its leaving event is a Disposal or a Transfer"):
        run([LINKED, tx], wallets=WALLETS)


@pytest.mark.parametrize("to", ["", 5])
def test_a_transfer_to_an_unnamed_account_is_refused_as_an_account_it_touches(to: object) -> None:
    # ADR 0046 §1: the accounts an event touches are read before its own checks, and must be named
    wd = Transfer("wd", "e", to, DAY, AT, "withdrawal", 100)  # type: ignore[arg-type]
    with raises("event 'wd': every account it touches is named"):
        run([wd])


def test_a_wallet_txs_leaving_event_id_cant_appear_again() -> None:
    pay = Disposal("d1", "w", DAY, AT, "spend", BTC - 1_000, D("50000.00"))
    outputs = (Output(0, BTC - 1_000, b"\x00\x14pay", event="d1"),)
    again = Acquisition("d1", "w", DAY, "buy", 100, D("1.00"))
    with raises("event 'd1' appears twice"):
        run([LINKED, wtx(pay, outputs), again], wallets=WALLETS)


# _checked_opening


def opening(
    *lots: OpeningLot, recorded_at: datetime = datetime(2024, 12, 20, tzinfo=UTC)
) -> OpeningAllocation:
    return OpeningAllocation("open", "x", date(2025, 1, 1), lots, recorded_at, "the actual unit method")


HELD: Event = Acquisition("a", "x", date(2023, 5, 1), "buy", 1_000, D("10.00"))


def test_an_opening_lot_may_date_from_the_genesis_block() -> None:
    result = run([HELD, opening(OpeningLot(1_000, D("10.00"), GENESIS))])
    assert [(lot.id, lot.acquired) for lot in result.holdings] == [("open@1", GENESIS)]


def test_an_opening_gift_may_be_received_on_the_donors_date() -> None:
    gift = OpeningLot(1_000, D("10.00"), date(2023, 5, 1), loss_basis=D("4.00"), received=date(2023, 5, 1))
    result = run([HELD, opening(gift)])
    assert [(lot.id, lot.loss_from) for lot in result.holdings] == [("open@1", date(2023, 5, 1))]


def test_an_opening_lot_cant_be_received_on_the_opening_day() -> None:
    gift = OpeningLot(1_000, D("10.00"), date(2023, 5, 1), received=date(2025, 1, 1))
    with raises("opening allocation 'open': a lot was received from its date to 2024-12-31"):
        run([HELD, opening(gift)])


def test_an_opening_lots_sats_are_checked_in_the_allocations_name() -> None:
    with raises("opening allocation 'open': sats must be a positive whole number no larger than the supply"):
        run([HELD, opening(OpeningLot(0, D("10.00"), date(2023, 5, 1)))])


@pytest.mark.parametrize(
    "lot",
    [
        OpeningLot(1_000, D("10.001"), date(2023, 5, 1)),
        OpeningLot(1_000, D("10.00"), date(2023, 5, 1), loss_basis=D("4.001"), received=date(2023, 6, 1)),
        OpeningLot(1_000, D("10.001"), date(2023, 5, 1), loss_basis=D("4.00"), received=date(2023, 6, 1)),
    ],
    ids=["basis", "loss_basis", "gift_basis"],
)
def test_an_opening_basis_that_isnt_cents_is_refused_in_the_allocations_name(lot: OpeningLot) -> None:
    with raises("event 'open': a USD amount has at most two fractional digits"):
        run([HELD, opening(lot)])


def test_an_opening_may_be_recorded_a_day_before_a_lots_date() -> None:
    # a day's slack: a UTC moment against a tax date
    lot = OpeningLot(1_000, D("10.00"), date(2024, 6, 2))
    result = run([HELD, opening(lot, recorded_at=datetime(2024, 6, 1, 23, tzinfo=UTC))])
    assert [lot.id for lot in result.holdings] == ["open@1"]


def test_an_opening_recorded_two_days_before_a_lots_date_is_refused() -> None:
    lot = OpeningLot(1_000, D("10.00"), date(2024, 6, 3))
    with raises("opening allocation 'open': it was made before a lot it allocates was bought"):
        run([HELD, opening(lot, recorded_at=datetime(2024, 6, 1, 23, tzinfo=UTC))])
