"""The engine's refusals and block details, word for word (`_check_shape`, `_checked_place`,
`_check_links`, `_checked_picks`, `_receive`; ADR 0041 §1, §3; ADR 0046 §1): what the user reads names
the event and the field it refuses. Synthetic figures."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from coinacct.tax.engine import (
    Acquisition,
    ChainPlace,
    Coin,
    EngineError,
    Event,
    Pick,
    Received,
    Transfer,
    Untraced,
    Wallet,
    WalletTx,
    run,
)
from tests.unit.tax.test_engine_chain_order import NOON, placed, spend
from tests.unit.tax.test_engine_wallets import AT, COIN, DAY, WALLETS, change

D = Decimal


def raises(message: str) -> Any:
    """The whole message, escaped: a check names what it refuses exactly."""
    return pytest.raises(EngineError, match=f"^{re.escape(message)}$")


def test_a_wallet_tx_without_inputs_is_refused_by_its_shape_before_its_account_is_looked_up() -> None:
    # `_check_shape` runs before the event is applied, so an empty input tuple is named as such even for
    # an account that isn't coin-traced (which `_checked_wallet_tx` would refuse first)
    tx = WalletTx("tx1", "z", DAY, AT, "t1", (), (change(0, 1_000, "z"),), None)
    with raises("wallet tx 'tx1': its inputs and outputs are tuples, with at least one input"):
        run([tx], wallets=WALLETS)


def test_a_negative_block_height_is_refused_naming_the_height() -> None:
    with raises("event 'txt1': its block height is a whole number, never negative"):
        run([*COIN, placed(spend("s", NOON), NOON, ChainPlace(-1, 0, NOON))], wallets=WALLETS)


def test_a_links_output_value_is_checked_in_the_events_name() -> None:
    # the link's sats (100) pass; its output's value (0) is refused, naming the arrival
    bad = Acquisition("L1", "w", date(2024, 1, 1), "buy", 100, D("1.00"), coins=(Coin("c:0", 100, 0),))
    with raises("event 'L1': sats must be a positive whole number no larger than the supply"):
        run([bad], wallets=WALLETS)


def test_a_pick_naming_no_lot_is_refused_as_a_choice() -> None:
    events: list[Event] = [
        Acquisition("b1", "x", date(2024, 1, 1), "buy", 100, D("1.00")),
        Transfer("t", "x", "y", DAY, AT, "withdrawal", 100, picks=(Pick("", 100),), identified_at=AT),
    ]
    with raises("event 't': a choice is a tuple of Picks naming lots"):
        run(events)


def test_a_received_coin_in_a_wallet_without_a_tracking_start_says_so() -> None:
    # ADR 0041 §3: the wallet blocks, and so does the received coin's part no link covers
    received = Received("r", "w", DAY, AT, "a:0", 1_000)
    result = run([received], wallets={"w": Wallet(None)})
    assert result.blocking == (
        Untraced("w", "no_tracking_start", "'w' has no tracking start"),
        Untraced("r", "no_tracking_start", "'w' has no tracking start"),
    )


def test_an_unlinked_withdrawal_into_a_wallet_moves_its_fee_with_its_sats_as_one_share() -> None:
    # 2 of a 7-sat $1.00 lot leave, 1 of them the fee; unlinked, the whole part moves at once and its
    # basis is one share, 2/7 of $1.00 = $0.29 (not 1/7 and then the fee's 1/6 of the rest, $0.28)
    events: list[Event] = [
        Acquisition("b1", "x", date(2024, 1, 1), "buy", 7, D("1.00")),
        Transfer("t", "x", "w", DAY, datetime(2025, 3, 1, 12, tzinfo=UTC), "withdrawal", 2, 1),
    ]
    result = run(events, wallets=WALLETS)
    assert [(m.into, m.sats, m.basis, m.carried_fee) for m in result.moves] == [("b1@t", 1, D("0.29"), 1)]
    assert {lot.id: (lot.sats, lot.basis) for lot in result.holdings} == {
        "b1": (5, D("0.71")),
        "b1@t": (1, D("0.29")),
    }
