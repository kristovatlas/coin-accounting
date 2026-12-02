"""Coin tracing's and Form 8949's refusals of malformed input, word for word (ADR 0041 §2, ADR 0043;
T-507): each names the transaction it is about, or what the caller must pass. Synthetic data only."""

from __future__ import annotations

import re
from typing import Any

import pytest

from coinacct.tax.engine import EngineError, run
from coinacct.tax.reports import form_8949
from coinacct.tax.tracing import Fragment, Input, Leaving, Output, trace
from tests.unit.tax.test_tax_kills_tracing_messages import PAY, change, coin, frag, wtx


def bad(value: Any) -> Any:
    """A value of the wrong type, passed on purpose."""
    return value


def exactly(message: str) -> str:
    """A `match` pattern for the whole message, word for word."""
    return f"^{re.escape(message)}$"


@pytest.mark.parametrize("sats", [0, -1, bad(True), bad("9000")])
def test_a_leaving_events_bad_sats_are_refused_naming_the_transaction(sats: Any) -> None:
    # `tracing._check`: the leaving event's sats are checked like any other amount, and the message names
    # the transaction
    with pytest.raises(
        EngineError, match=exactly("tx t1: sats must be a positive whole number no larger than the supply")
    ):
        trace(wtx([coin(frag("L1", 10_000))], [Output(0, 9_000, PAY, event="s")], Leaving("s", "sell", sats)))


@pytest.mark.parametrize(
    "fragment",
    [
        bad(("L1", 10_000)),
        Fragment("", 10_000, frag("L1", 1).entered, "e"),
        Fragment("L1", 10_000, frag("L1", 1).entered, bad(None)),
    ],
)
def test_a_malformed_lot_fragment_is_refused_naming_the_transaction(fragment: Any) -> None:
    # `tracing._check_input`
    message = "tx t1: a lot fragment must be a Fragment with a lot and an event"
    with pytest.raises(EngineError, match=exactly(message)):
        trace(wtx([Input("w", 10_000, (fragment,), 0)], [change(0, 9_000)]))


@pytest.mark.parametrize("vout", [bad(True), bad(False), bad("0"), -1])
def test_an_output_whose_vout_isnt_a_whole_number_is_refused(vout: Any) -> None:
    # `tracing.check_outputs`: a bool is not a vout, and text never reaches a comparison
    with pytest.raises(EngineError, match=exactly("tx t1: a vout must be a whole number of 0 or more")):
        trace(wtx([coin(frag("L1", 10_000))], [change(vout, 9_000)]))


@pytest.mark.parametrize("fees", [bad("fee"), bad(["fee"]), bad(iter(()))])
def test_form_8949_refuses_broker_fees_that_arent_a_list_or_tuple_of_broker_fees(fees: Any) -> None:
    message = "a broker's fee rows are a list or tuple of BrokerFees"
    with pytest.raises(EngineError, match=exactly(message)):
        form_8949(run([]), {}, 2025, blocking=(), broker_fees=fees)
