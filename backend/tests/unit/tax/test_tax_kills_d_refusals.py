"""Refusals that name what they refuse (PLAN §8; ADR 0011, ADR 0041 §2; T-509): a Form 8949 override
names its disposal, a holding too large to value names its lot, and coin tracing names the transaction
whose input or leaving event is malformed. Synthetic data and hand-worked figures only."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from coinacct.tax.engine import Acquisition, Disposal, EngineError, Event, run
from coinacct.tax.reports import Sale, form_8949, holdings
from coinacct.tax.tracing import Fragment, Input, Leaving, Output, WalletTx, trace

D = Decimal
T0 = datetime(2024, 1, 1, tzinfo=UTC)
CHANGE = b"\x00\x14chg"


def exactly(message: str) -> str:
    """A `match` pattern for the whole message, word for word."""
    return f"^{re.escape(message)}$"


def bad(value: Any) -> Any:
    """A value of the wrong type, passed on purpose."""
    return value


# --- reports -----------------------------------------------------------------------------------------


def test_a_bad_override_names_its_disposal_word_for_word() -> None:
    # `_check_overrides` runs for each of the year's sales and says which disposal's override is wrong
    events: list[Event] = [
        Acquisition("b1", "x", date(2025, 1, 1), "buy", 1_000, D("10.00")),
        Disposal("s1", "x", date(2025, 3, 1), datetime(2025, 3, 1, 12, tzinfo=UTC), "sell", 500, D("8.00")),
    ]
    sale = Sale("exchange", True, override_short="L", reason="no form")
    with pytest.raises(
        EngineError, match=exactly("disposal 's1': box 'L' isn't one for its short-term rows")
    ):
        form_8949(run(events), {"s1": sale}, 2025, blocking=())


def test_a_holding_too_large_to_value_names_its_lot() -> None:
    events: list[Event] = [Acquisition("big", "x", date(2025, 1, 1), "buy", 2_000_000_000_000_000, D("1.00"))]
    with pytest.raises(EngineError, match=exactly("lot 'big': its value at that price is too large")):
        holdings(events, run(events), run(events), date(2025, 1, 2), D("999999999999999.99"), blocking=())


# --- tracing -----------------------------------------------------------------------------------------


def test_an_input_that_isnt_an_input_names_the_transaction() -> None:
    tx = WalletTx("t1", "w", (bad("coin"),), (Output(0, 9_000, CHANGE, account="w", kind="self_custody"),))
    with pytest.raises(
        EngineError, match=exactly("tx t1: an input must be an Input, its account a name or None")
    ):
        trace(tx)


def test_a_leaving_event_without_an_id_names_the_transaction() -> None:
    coin = Input("w", 10_000, (Fragment("L1", 10_000, T0, "e-L1"),), 0)
    tx = WalletTx(
        "t1", "w", (coin,), (Output(0, 9_000, b"\x00\x14pay", event="s"),), Leaving("", "sell", 9_000)
    )
    with pytest.raises(EngineError, match=exactly("tx t1: the leaving event must be a Leaving with an id")):
        trace(tx)
