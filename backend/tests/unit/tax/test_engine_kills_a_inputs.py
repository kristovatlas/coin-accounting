"""The lot engine's input checks and the exact words of what it refuses or blocks (PLAN §7; ADRs 0009,
0041, 0046; T-501, T-509): every message names the event at fault. Hand-worked figures."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from coinacct.tax.engine import (
    GENESIS,
    Acquisition,
    ChainPlace,
    Coin,
    Disposal,
    EngineError,
    Event,
    MissingLots,
    OpeningBasisAdded,
    OpeningLot,
    Pick,
    Transfer,
    Untraced,
    run,
)
from tests.unit.tax.test_engine_chain_order import NOON, placed, spend
from tests.unit.tax.test_engine_opening import GIFT, opening
from tests.unit.tax.test_engine_wallets import COIN, WALLETS

D = Decimal
GIFT_DAY = date(2024, 3, 1)
SOLD = date(2025, 2, 1)


def gift_from(donor_acquired: date) -> Acquisition:
    return Acquisition("g", "x", GIFT_DAY, "gift_in", 1_000, D("10.00"), D("6.00"), donor_acquired)


@pytest.mark.parametrize("donor_acquired", [GENESIS, GIFT_DAY], ids=["the-genesis-day", "the-gift-day"])
def test_a_donors_date_may_be_the_genesis_day_or_the_gift_day_itself(donor_acquired: date) -> None:
    # "from genesis to it", both ends included: the gain basis is held from the donor's date
    (lot,) = run([gift_from(donor_acquired)]).holdings
    assert (lot.acquired, lot.basis, lot.loss_basis, lot.loss_from) == (
        donor_acquired,
        D("10.00"),
        D("6.00"),
        GIFT_DAY,
    )


@pytest.mark.parametrize(
    "acquisition",
    [
        Acquisition("g", "x", GIFT_DAY, "gift_in", 10, D("10.00"), D("6.001"), date(2020, 1, 1)),
        Acquisition("g", "x", GIFT_DAY, "gift_in", 10, D("10.001"), D("6.00"), date(2020, 1, 1)),
        Acquisition("g", "x", GIFT_DAY, "buy", 10, D("10.001")),
    ],
    ids=["a-gifts-fmv", "a-gifts-donor-basis", "a-buys-cost"],
)
def test_an_amount_that_isnt_whole_cents_is_refused_naming_its_event_t502(acquisition: Acquisition) -> None:
    with pytest.raises(EngineError, match=r"^event 'g': a USD amount has at most two fractional digits$"):
        run([acquisition])


def test_a_link_of_no_sats_is_refused_naming_its_event() -> None:
    linked = Acquisition("a", "w", date(2024, 1, 1), "buy", 10, D("1.00"), coins=(Coin("c:0", 0, 10),))
    with pytest.raises(EngineError, match=r"^event 'a': sats must be a positive whole number"):
        run([linked], wallets=WALLETS)


def test_a_pick_of_no_sats_is_refused_naming_its_event() -> None:
    bought = Acquisition("b", "x", date(2024, 1, 1), "buy", 10, D("1.00"))
    moment = datetime(2025, 3, 1, 12, tzinfo=UTC)
    sale = Disposal("s", "x", date(2025, 3, 1), moment, "sell", 10, D("2.00"), (Pick("b", 0),), moment)
    with pytest.raises(EngineError, match=r"^event 's': sats must be a positive whole number"):
        run([bought, sale])


def test_an_identification_time_that_isnt_utc_is_refused_naming_its_event() -> None:
    bought = Acquisition("b", "x", date(2024, 1, 1), "buy", 10, D("1.00"))
    moment = datetime(2025, 3, 1, 12, tzinfo=UTC)
    naive = datetime(2025, 3, 1, 9)  # deliberately without a time zone
    sale = Disposal("s", "x", date(2025, 3, 1), moment, "sell", 10, D("2.00"), (Pick("b", 10),), naive)
    with pytest.raises(
        EngineError, match=r"^event 's': its identification time must be a timezone-aware UTC datetime$"
    ):
        run([bought, sale])


def test_a_withdrawal_from_an_account_whose_recorded_lots_were_used_up_is_missing_basis_adr0009() -> None:
    # x's buy was entered and sold: its shortfall is missing basis, never a new lot of unknown basis
    events: list[Event] = [
        Acquisition("b", "x", date(2024, 1, 1), "buy", 10, D("1.00")),
        Disposal("s", "x", SOLD, datetime(2025, 2, 1, 12, tzinfo=UTC), "sell", 10, D("2.00")),
        Transfer("wd", "x", "y", SOLD, datetime(2025, 2, 1, 13, tzinfo=UTC), "withdrawal", 5),
    ]
    result = run(events)
    assert result.created == ()
    assert result.blocking == (MissingLots("wd", 5, D("0.00")),)


def test_a_blocked_self_transfer_that_names_lots_blocks_once_with_its_reason() -> None:
    # #243: a self-transfer from an account that isn't coin-traced blocks, figured by FIFO whatever it
    # names; that provisional figuring is no second self-transfer to block
    late = datetime(2024, 3, 1, 18, tzinfo=UTC)
    events: list[Event] = [
        Acquisition("b1", "z", date(2023, 11, 1), "buy", 10, D("1.00")),
        Acquisition("b2", "z", date(2023, 12, 1), "buy", 10, D("2.00")),
        Transfer(
            "t1",
            "z",
            "v",
            date(2024, 3, 1),
            datetime(2024, 3, 1, 12, tzinfo=UTC),
            "self_transfer",
            10,
            0,
            picks=(Pick("b2", 10),),
            identified_at=late,
        ),
    ]
    result = run(events, wallets=WALLETS)
    assert result.blocking == (
        Untraced("t1", "mixed_transfer", "a self-transfer from 'z', which isn't coin-traced"),
    )
    assert [m.lot for m in result.moves] == ["b1"]


def test_a_chain_event_run_after_an_off_chain_event_recorded_after_its_block_says_which() -> None:
    withdrawal = Transfer("x", "ex", "w", date(2025, 3, 1), NOON + timedelta(minutes=10), "withdrawal", 1_000)
    moved = placed(
        spend("s", NOON + timedelta(minutes=20)), NOON + timedelta(minutes=20), ChainPlace(100, 3, NOON)
    )
    result = run(
        [Acquisition("e", "ex", date(2024, 1, 1), "buy", 1_000, D("1.00")), *COIN, withdrawal, moved],
        wallets=WALLETS,
    )
    assert Untraced("txt1", "chain_order", "it runs after 'x', recorded after its block") in result.blocking


def test_an_allocation_raising_only_a_gifts_gain_basis_blocks_as_basis_added() -> None:
    # the gift's $10 donor basis becomes $11, its $6 loss basis unchanged: $1 of gain-side basis from
    # nothing, though the loss side holds no more than before (Rev. Proc. 2024-28 §5.02(2))
    raised = opening(
        OpeningLot(1_000, D("11.00"), date(2020, 1, 1), loss_basis=D("6.00"), received=date(2024, 3, 1))
    )
    blocking = run([GIFT, raised]).blocking
    assert OpeningBasisAdded(D("11.00"), D("10.00"), D("6.00"), D("6.00")) in blocking
