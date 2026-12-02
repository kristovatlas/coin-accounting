"""The opening allocation's comparison of loss bases, a wallet transaction's input outpoint and a chain
place's position, refused with their exact messages (ADR 0008 §6, ADR 0041 §1, ADR 0046 §1; T-509):
hand-worked figures, synthetic data."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from coinacct.tax.engine import (
    ZERO,
    Acquisition,
    ChainPlace,
    EngineError,
    Event,
    OpeningAllocation,
    OpeningDiffers,
    OpeningLot,
    Spent,
    run,
)
from tests.unit.tax.test_engine_chain_order import NOON, placed, spend
from tests.unit.tax.test_engine_wallets import BTC, COIN, WALLETS, bad_wallet_tx

D = Decimal
DAY = date(2025, 1, 1)
RECORDED = datetime(2024, 12, 20, tzinfo=UTC)


def bad(value: Any) -> Any:
    """A value of the wrong type, passed on purpose."""
    return value


def exactly(message: str) -> str:
    """A `match` pattern for the whole message, word for word."""
    return f"^{re.escape(message)}$"


def test_replaced_lots_without_a_loss_basis_add_up_to_no_loss_basis() -> None:
    # `_opening_groups`: two lots bought the same day ($6 and $4, neither a gift, so no loss basis) fall in
    # one group. The allocation gives them $12: the warning compares that with the $10 replaced, and the
    # replaced loss basis stays $0 (each lot's is none), never the first lot's $6 cost.
    bought = date(2023, 5, 1)
    events: list[Event] = [
        Acquisition("a", "x", bought, "buy", 600, D("6.00")),
        Acquisition("b", "x", bought, "buy", 400, D("4.00")),
        OpeningAllocation(
            "open", "x", DAY, (OpeningLot(1_000, D("12.00"), bought),), RECORDED, "the actual unit method"
        ),
    ]
    result = run(events)
    assert result.opening_differs == (
        OpeningDiffers(bought, False, 1_000, D("12.00"), 1_000, D("10.00"), None, ZERO, ZERO, False, bought),
    )


def test_a_wallet_tx_input_whose_outpoint_isnt_text_is_refused() -> None:
    # `_checked_wallet_tx`: a Spent whose outpoint isn't a string is refused with the message, never a crash
    event = bad_wallet_tx(inputs=(Spent(bad(7), BTC, "w"),))
    message = "wallet tx 'tx1': an input is a Spent naming its outpoint (txid:vout)"
    with pytest.raises(EngineError, match=exactly(message)):
        run([*COIN, event], wallets=WALLETS)


def test_a_negative_block_position_is_named_in_the_refusal() -> None:
    # `_checked_place`: the message names the field that is wrong, the transaction's position in its block
    with pytest.raises(
        EngineError, match=exactly("event 'txt1': its block position is a whole number, never negative")
    ):
        run([*COIN, placed(spend("s", NOON), NOON, ChainPlace(100, -1, NOON))], wallets=WALLETS)
