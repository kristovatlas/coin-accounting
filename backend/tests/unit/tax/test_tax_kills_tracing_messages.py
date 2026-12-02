"""Coin tracing's exact block details and refusals (ADR 0041 §2 and §3; T-507, T-509): what the user (a
block's detail) or the caller (an `EngineError`) reads, worded in full, and the fragments' dates and
events carried through every cut. Synthetic figures only, worked by hand."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from coinacct.domain.chain import MAX_SATS
from coinacct.tax.engine import EngineError
from coinacct.tax.tracing import Blocked, Fragment, Input, Leaving, Output, Traced, WalletTx, trace

T0 = datetime(2024, 1, 1, tzinfo=UTC)
PAY = b"\x00\x14pay"
CHANGE = b"\x00\x14chg"


def bad(value: Any) -> Any:
    """A value of the wrong type, passed on purpose."""
    return value


def frag(lot: str, sats: int, days: int = 0) -> Fragment:
    return Fragment(lot, sats, T0 + timedelta(days=days), f"e-{lot}")


def coin(*fragments: Fragment, account: str | None = "w", vin: int = 0) -> Input:
    return Input(account, sum(f.sats for f in fragments), fragments, vin)


def change(vout: int, value: int) -> Output:
    return Output(vout, value, CHANGE, account="w", kind="self_custody")


def wtx(inputs: list[Input], outputs: list[Output], leaving: Leaving | None = None) -> WalletTx:
    return WalletTx("t1", "w", tuple(inputs), tuple(outputs), leaving)


def exactly(message: str) -> str:
    """A `match` pattern for the whole message, word for word."""
    return f"^{re.escape(message)}$"


# --- block details ---------------------------------------------------------------------------------


def test_a_transaction_whose_every_sat_goes_to_the_fee_says_so() -> None:
    result = trace(wtx([coin(frag("L1", 10_000))], [Output(0, 0, b"\x6a")]))
    assert result == Blocked("t1", "fee_only", "every sat goes to the fee")


def test_inputs_from_several_other_accounts_are_all_named_in_order() -> None:
    inputs = [
        coin(frag("L1", 5_000)),
        coin(frag("L2", 5_000), account="w3", vin=1),
        coin(frag("L3", 5_000), account="w2", vin=2),
    ]
    result = trace(wtx(inputs, [change(0, 14_000)]))
    assert result == Blocked("t1", "several_accounts", "inputs from accounts 'w2', 'w3'")


def test_one_unclassified_output_has_no_recorded_event() -> None:
    result = trace(wtx([coin(frag("L1", 10_000))], [Output(3, 9_000, PAY)]))
    assert result == Blocked("t1", "unclassified_output", "output 3 has no recorded event")


@pytest.mark.parametrize(
    ("outputs", "detail"),
    [
        ([Output(0, 6_000, PAY, event="s")], "event 's' has 5000 sats, its output 0 has 6000"),
        (
            [Output(0, 4_000, PAY, event="s"), Output(1, 2_000, PAY, event="s")],
            "event 's' has 5000 sats, its outputs 0, 1 have 6000",
        ),
        (
            [
                Output(0, 2_000, PAY, event="s"),
                Output(1, 2_000, b"\x00b", event="s"),
                Output(2, 2_000, b"\x00c", event="s"),
            ],
            "event 's' has 5000 sats, its outputs 0, 1, 2 have 6000",
        ),
    ],
)
def test_an_amount_mismatch_names_the_events_sats_and_its_outputs(outputs: list[Output], detail: str) -> None:
    result = trace(wtx([coin(frag("L1", 10_000))], outputs, Leaving("s", "sell", 5_000)))
    assert result == Blocked("t1", "amount_mismatch", detail)


# --- fragments keep their dates and events ----------------------------------------------------------


def test_every_cut_of_a_lot_keeps_its_date_and_event() -> None:
    # L1 (6,000) is cut between the sale (5,000) and the fee (1,000); L2 is cut between the fee and the
    # change: each part is the lot's, with the moment it reached the user and its event
    l1, l2 = frag("L1", 6_000, 0), frag("L2", 4_000, 5)
    result = trace(
        wtx([coin(l1, l2)], [Output(0, 5_000, PAY, event="s"), change(1, 3_000)], Leaving("s", "sell", 5_000))
    )
    assert isinstance(result, Traced)
    assert result.outputs == (
        (0, (Fragment("L1", 5_000, l1.entered, "e-L1"),)),
        (1, (Fragment("L2", 3_000, l2.entered, "e-L2"),)),
    )
    assert result.fee == (
        Fragment("L1", 1_000, l1.entered, "e-L1"),
        Fragment("L2", 1_000, l2.entered, "e-L2"),
    )


def test_a_coin_holding_the_whole_supply_can_be_spent() -> None:
    # MAX_SATS is the most a coin, a lot or an output can hold (`_sats` refuses only above it)
    result = trace(wtx([coin(frag("L1", MAX_SATS))], [change(0, MAX_SATS - 1_000)]))
    assert isinstance(result, Traced)
    assert result.outputs == ((0, (Fragment("L1", MAX_SATS - 1_000, T0, "e-L1"),)),)


# --- refusals: the caller's errors, each named for its transaction ----------------------------------


def test_a_transaction_without_a_txid_raises() -> None:
    with pytest.raises(EngineError, match=exactly("trace needs a WalletTx with a txid and an account")):
        trace(WalletTx("", "w", (coin(frag("L1", 1)),), ()))
    with pytest.raises(EngineError, match=exactly("trace needs a WalletTx with a txid and an account")):
        trace(bad("t1"))


@pytest.mark.parametrize(
    ("inputs", "outputs"),
    [
        ((coin(frag("L1", 10_000)),), bad([change(0, 9_000)])),
        (bad([coin(frag("L1", 10_000))]), (change(0, 9_000),)),
        ((), ()),
    ],
)
def test_inputs_and_outputs_are_tuples_with_an_input(inputs: Any, outputs: Any) -> None:
    message = "tx t1: the inputs and outputs must be tuples, with at least one input"
    with pytest.raises(EngineError, match=exactly(message)):
        trace(WalletTx("t1", "w", inputs, outputs))


@pytest.mark.parametrize(
    ("inputs", "outputs", "leaving", "message"),
    [
        (
            [coin(frag("L1", 1), frag("L1", 2, 3))],
            [change(0, 2)],
            None,
            "tx t1: lot 'L1' has parts with different dates or events",
        ),
        (
            [coin(frag("L1", 10_000))],
            [change(0, 9_000)],
            Leaving("s", "sell", 9_000),
            "tx t1: leaving event 's' pays no output",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, PAY, event="s")],
            Leaving("s", bad("Sell"), 9_000),
            "tx t1: unknown leaving kind",
        ),
        (
            [coin(frag("L1", 10_000)), Input(None, MAX_SATS + 1, (), 1)],
            [change(0, 9_000)],
            None,
            "tx t1: sats must be a positive whole number no larger than the supply",
        ),
        (
            [coin(frag("L1", 10_000)), Input(None, bad(True), (), 1)],
            [change(0, 9_000)],
            None,
            "tx t1: sats must be a positive whole number no larger than the supply",
        ),
        (
            [Input("w", 10_000, (frag("L1", 10_000), frag("L2", 0)), 0)],
            [change(0, 9_000)],
            None,
            "tx t1: sats must be a positive whole number no larger than the supply",
        ),
        (
            [coin(Fragment("L1", 10_000, datetime(2024, 1, 1), "e"))],
            [change(0, 9_000)],
            None,
            "tx t1: a lot's date must be a timezone-aware UTC datetime",
        ),
        (
            [Input("w", 10_000, (frag("L1", 9_000),), 0)],
            [change(0, 9_000)],
            None,
            "tx t1: an input's lots don't add up to its value",
        ),
        (
            [Input(None, 10_000, (frag("L1", 10_000),), 0)],
            [change(0, 9_000)],
            None,
            "tx t1: an input the user doesn't own carries lots",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, PAY, event=bad(7))],
            None,
            "tx t1: an output must be an Output, its account and event names or None",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, CHANGE, account="w", kind="custodial")],
            None,
            "tx t1: a change output is the wallet's own, so self-custody",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 0, b"\x6a", event="s"), Output(1, 9_000, PAY, event="s")],
            Leaving("s", "sell", 9_000),
            "tx t1: a zero-value output pays no event",
        ),
        (
            [coin(frag("L1", 10_000))],
            [change(0, -1)],
            None,
            "tx t1: sats must be a positive whole number no larger than the supply",
        ),
    ],
)
def test_inconsistent_input_raises_naming_the_transaction(
    inputs: list[Input], outputs: list[Output], leaving: Leaving | None, message: str
) -> None:
    with pytest.raises(EngineError, match=exactly(message)):
        trace(wtx(inputs, outputs, leaving))


def test_an_unowned_coins_value_is_checked_though_it_carries_no_lots() -> None:
    # the input the user doesn't own blocks the transaction ("shared"), but its value is checked first
    good = trace(wtx([coin(frag("L1", 10_000)), Input(None, 5_000, (), 1)], [change(0, 9_000)]))
    assert good == Blocked("t1", "shared", "input 1 isn't the user's")
    with pytest.raises(EngineError, match=r"^tx t1: sats must be"):
        trace(wtx([coin(frag("L1", 10_000)), Input(None, -5, (), 1)], [change(0, 9_000)]))
