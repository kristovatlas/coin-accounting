"""Coin tracing through one wallet transaction (ADR 0041 §2 and §3; T-507, T-508, T-509). The two worked
examples are ADR 0041's own; every other figure is worked by hand."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from coinacct.tax.engine import EngineError
from coinacct.tax.tracing import (
    Blocked,
    FeeCarry,
    Fragment,
    Input,
    Leaving,
    LeavingKind,
    Output,
    Traced,
    WalletTx,
    trace,
)

BTC = 100_000_000
T0 = datetime(2024, 1, 1, tzinfo=UTC)
PAY = b"\x00\x14pay"
CHANGE = b"\x00\x14chg"
DEST = b"\x00\x14dst"


def bad(value: Any) -> Any:
    """A value of the wrong type, passed on purpose."""
    return value


def frag(lot: str, sats: int, days: int = 0, event: str | None = None) -> Fragment:
    return Fragment(lot, sats, T0 + timedelta(days=days), event or f"e-{lot}")


def coin(*fragments: Fragment, account: str | None = "w", vin: int = -1) -> Input:
    """A coin; `tx` numbers the vins of coins left at -1 by their position."""
    return Input(account, sum(f.sats for f in fragments), fragments, vin)


def tx(inputs: list[Input], outputs: list[Output], leaving: Leaving | None = None, **kw: Any) -> WalletTx:
    """A transaction: coins left at vin -1 take their position; a deposit or transfer that names no
    account goes to its first leaving output's (the tests that check a mismatch name one)."""
    numbered = tuple(
        replace(i, vin=n) if isinstance(i, Input) and i.vin == -1 else i for n, i in enumerate(inputs)
    )
    carried = isinstance(leaving, Leaving) and leaving.kind in ("deposit", "transfer")
    if carried and leaving is not None and leaving.account is None:
        # the event's account is its first leaving output's, unless that is the wallet itself or nobody:
        # then another account, so the output's owner doesn't fit (the mismatch tests)
        own = kw.get("account", "w")
        to = sorted((o.vout, o.account) for o in outputs if isinstance(o, Output) and o.event == leaving.id)
        dest = to[0][1] if to and to[0][1] not in (None, own) else "elsewhere"
        leaving = replace(leaving, account=dest)
    return WalletTx(kw.get("txid", "t1"), kw.get("account", "w"), numbered, tuple(outputs), leaving)


def lots(parts: tuple[Fragment, ...]) -> list[tuple[str, int]]:
    return [(f.lot, f.sats) for f in parts]


def traced(t: WalletTx) -> Traced:
    result = trace(t)
    assert isinstance(result, Traced), result
    return result


def by_vout(result: Traced) -> dict[int, list[tuple[str, int]]]:
    return {vout: lots(parts) for vout, parts in result.outputs}


# ADR 0041's coin: 1 BTC holding L1 (0.4, oldest) and L2 (0.6).
ADR_COIN = coin(frag("L1", 40_000_000, 0), frag("L2", 60_000_000, 10))


@pytest.mark.parametrize("change_first", [False, True])
def test_adr_worked_example_spend(change_first: bool) -> None:
    pay = Output(0, 50_000_000, PAY, event="s1")
    change = Output(1, 49_990_000, CHANGE, account="w", kind="self_custody")
    outputs = [change, pay] if change_first else [pay, change]
    result = traced(tx([ADR_COIN], outputs, Leaving("s1", "spend", 50_000_000)))
    assert by_vout(result) == {0: [("L1", 40_000_000), ("L2", 10_000_000)], 1: [("L2", 49_990_000)]}
    assert lots(result.fee) == [("L2", 10_000)]
    assert result.carries == ()  # a spend's fee is part of the disposal: no carry


@pytest.mark.parametrize("change_first", [False, True])
def test_adr_worked_example_transfer(change_first: bool) -> None:
    dest = Output(0, 50_000_000, DEST, account="w2", kind="self_custody", event="x1")
    change = Output(1, 49_990_000, CHANGE, account="w", kind="self_custody")
    outputs = [change, dest] if change_first else [dest, change]
    result = traced(tx([ADR_COIN], outputs, Leaving("x1", "transfer", 50_000_000)))
    assert by_vout(result) == {0: [("L1", 40_000_000), ("L2", 10_000_000)], 1: [("L2", 49_990_000)]}
    # The fee's L2 basis passes to the destination's L2 fragment.
    assert result.carries == (FeeCarry("L2", 10_000, 0, "L2"),)


def test_fee_lot_not_on_the_destination_carries_onto_its_oldest_fragment() -> None:
    c = coin(frag("L1", 50_000_000, 0), frag("L2", 50_000_000, 10))
    dest = Output(3, 50_000_000, DEST, account="x", kind="custodial", event="d1")
    change = Output(4, 49_990_000, CHANGE, account="w", kind="self_custody")
    result = traced(tx([c], [dest, change], Leaving("d1", "deposit", 50_000_000)))
    assert by_vout(result) == {3: [("L1", 50_000_000)], 4: [("L2", 49_990_000)]}
    assert result.carries == (FeeCarry("L2", 10_000, 3, "L1"),)


def test_fallback_carry_goes_to_the_destinations_oldest_fragment() -> None:
    c = coin(frag("L1", 300, 0), frag("L2", 300, 1), frag("L3", 1_000, 2))
    dest = Output(0, 600, DEST, account="w2", kind="self_custody", event="x1")
    change = Output(1, 900, CHANGE, account="w", kind="self_custody")
    result = traced(tx([c], [dest, change], Leaving("x1", "transfer", 600)))
    assert by_vout(result) == {0: [("L1", 300), ("L2", 300)], 1: [("L3", 900)]}
    # The fee's L3 isn't on the destination: its basis goes to the destination's oldest fragment, L1.
    assert result.carries == (FeeCarry("L3", 100, 0, "L1"),)


def test_identical_destinations_block_when_one_would_take_the_fee_basis() -> None:
    c = coin(frag("L1", 3_000))
    outs = [
        Output(0, 1_000, DEST, account="x", kind="custodial", event="d"),
        Output(1, 1_000, DEST, account="x", kind="custodial", event="d"),
    ]
    blocked = trace(
        tx(
            [c],
            [*outs, Output(2, 900, CHANGE, account="w", kind="self_custody")],
            Leaving("d", "deposit", 2_000),
        )
    )
    assert blocked == Blocked(
        "t1", "identical_outputs", "outputs 0, 1 would get different basis from the fee"
    )


def test_identical_outputs_across_roles_count_as_identical() -> None:
    c = coin(frag("L1", 1_000), frag("L2", 1_000, 1))
    outs = [
        Output(0, 1_000, CHANGE, account="w2", kind="self_custody", event="x"),
        Output(1, 1_000, CHANGE, account="w", kind="self_custody"),
    ]
    blocked = trace(tx([c, coin(frag("L3", 100, 2))], outs, Leaving("x", "transfer", 1_000)))
    assert blocked == Blocked(
        "t1", "identical_outputs", "outputs 0, 1 would get different lots and basis from the fee"
    )


def test_a_sales_fee_carries_nothing_adr0043() -> None:
    # A sale's fee lots are part of the disposal (ADR 0043): the engine adds their basis to the sale's
    # row, so nothing is carried onto an output
    result = traced(
        tx(
            [ADR_COIN],
            [Output(0, 99_990_000, PAY, event="s")],
            Leaving("s", "sell", 99_990_000),
        )
    )
    assert lots(result.fee) == [("L2", 10_000)]
    assert result.carries == ()


def test_a_fee_carries_to_the_first_destination_holding_its_lot() -> None:
    # One lot spans both deposit outputs and the fee: its basis goes to the larger output's fragment
    c = coin(frag("L1", 3_000))
    result = traced(
        tx(
            [c],
            [
                Output(0, 1_000, DEST, account="x", kind="custodial", event="d"),
                Output(1, 1_500, CHANGE, account="x", kind="custodial", event="d"),
            ],
            Leaving("d", "deposit", 2_500),
        )
    )
    assert [(k.lot, k.sats, k.vout, k.onto) for k in result.carries] == [("L1", 500, 1, "L1")]


def test_a_fallback_carry_goes_to_the_first_destinations_oldest_fragment() -> None:
    # The fee's lot L3 is on no destination: its basis goes to the larger destination's oldest fragment
    c = coin(frag("L1", 1_000), frag("L2", 1_500, 1), frag("L3", 100, 2))
    result = traced(
        tx(
            [c],
            [
                Output(0, 1_000, DEST, account="x", kind="custodial", event="d"),
                Output(1, 1_500, CHANGE, account="x", kind="custodial", event="d"),
            ],
            Leaving("d", "deposit", 2_500),
        )
    )
    assert [(k.lot, k.vout, k.onto) for k in result.carries] == [("L3", 1, "L1")]


def test_fee_spanning_two_lots_carries_each() -> None:
    c = coin(frag("L1", 1_000, 0), frag("L2", 5_000, 1), frag("L3", 10_000, 2))
    dest = Output(0, 900, DEST, account="x", kind="custodial", event="d1")
    change = Output(1, 10_000, CHANGE, account="w", kind="self_custody")
    result = traced(tx([c], [dest, change], Leaving("d1", "deposit", 900)))
    # The destination takes L1 900; the fee 5,100: L1 100 then L2 5,000; the change L3.
    assert lots(result.fee) == [("L1", 100), ("L2", 5_000)]
    assert result.carries == (FeeCarry("L1", 100, 0, "L1"), FeeCarry("L2", 5_000, 0, "L1"))


def test_consolidation_fee_goes_first_and_carries_to_the_change() -> None:
    a = coin(frag("L1", 3_000, 0))
    b = coin(frag("L2", 7_000, 1))
    result = traced(tx([b, a], [Output(0, 9_000, CHANGE, account="w", kind="self_custody")]))
    assert lots(result.fee) == [("L1", 1_000)]
    assert by_vout(result) == {0: [("L1", 2_000), ("L2", 7_000)]}
    assert result.carries == (FeeCarry("L1", 1_000, 0, "L1"),)


@pytest.mark.parametrize("kind", ["sell", "spend", "gift_out"])
def test_disposal_fees_are_not_carried(kind: LeavingKind) -> None:
    result = traced(
        tx([coin(frag("L1", 10_000))], [Output(0, 9_000, PAY, event="e")], Leaving("e", kind, 9_000))
    )
    assert lots(result.fee) == [("L1", 1_000)]
    assert result.carries == ()


def test_lots_leave_oldest_first_across_coins() -> None:
    newer = coin(frag("L2", 5_000, 5))
    older = coin(frag("L1", 5_000, 1))
    result = traced(tx([newer, older], [Output(0, 6_000, PAY, event="s")], Leaving("s", "sell", 6_000)))
    assert by_vout(result)[0] == [("L1", 5_000), ("L2", 1_000)]


def test_same_moment_lots_order_by_event_id() -> None:
    c = coin(frag("La", 5_000, 0, event="e-2"), frag("Lb", 5_000, 0, event="e-1"))
    result = traced(tx([c], [Output(0, 5_000, PAY, event="s")], Leaving("s", "sell", 5_000)))
    assert by_vout(result)[0] == [("Lb", 5_000)]


def test_parts_of_one_lot_on_two_coins_merge() -> None:
    result = traced(
        tx(
            [coin(frag("L1", 2_000)), coin(frag("L1", 3_000))],
            [Output(0, 4_000, PAY, event="s"), Output(1, 1_000, CHANGE, account="w", kind="self_custody")],
            Leaving("s", "sell", 4_000),
        )
    )
    assert by_vout(result) == {0: [("L1", 4_000)], 1: [("L1", 1_000)]}
    assert result.fee == ()


def test_several_outputs_of_one_event_fill_largest_first_then_by_script() -> None:
    c = coin(frag("L1", 1_000, 0), frag("L2", 2_000, 1), frag("L3", 3_000, 2))
    outs = [
        Output(0, 1_000, b"\x02", event="s"),
        Output(1, 3_000, b"\x09", event="s"),
        Output(2, 1_000, b"\x01", event="s"),
    ]
    result = traced(tx([c], outs, Leaving("s", "spend", 5_000)))
    # Order: vout 1 (3,000), then vout 2 (script 01), then vout 0 (script 02).
    assert by_vout(result) == {1: [("L1", 1_000), ("L2", 2_000)], 2: [("L3", 1_000)], 0: [("L3", 1_000)]}
    assert lots(result.fee) == [("L3", 1_000)]


def test_zero_value_outputs_get_nothing_and_never_block() -> None:
    result = traced(
        tx(
            [coin(frag("L1", 10_000))],
            [Output(0, 0, b"\x6a"), Output(1, 9_000, PAY, event="s")],
            Leaving("s", "sell", 9_000),
        )
    )
    assert by_vout(result) == {1: [("L1", 9_000)]}


def test_identical_outputs_block_only_when_their_lots_differ() -> None:
    outs = [Output(0, 4_000, PAY, event="s"), Output(1, 4_000, PAY, event="s")]
    c = coin(frag("L1", 4_000), frag("L2", 4_000, 1), frag("L3", 1_000, 2))
    blocked = trace(tx([c], outs, Leaving("s", "sell", 8_000)))
    assert isinstance(blocked, Blocked) and blocked.reason == "identical_outputs"
    single = coin(frag("L1", 9_000))
    assert isinstance(trace(tx([single], outs, Leaving("s", "sell", 8_000))), Traced)


def test_a_deposit_must_reach_an_exchange_and_a_transfer_a_wallet() -> None:
    c = [coin(frag("L1", 10_000))]
    to_wallet = Output(0, 9_000, DEST, account="w2", event="d", kind="self_custody")
    to_exchange = Output(0, 9_000, DEST, account="x", event="d", kind="custodial")
    for out, kind in ((to_wallet, "deposit"), (to_exchange, "transfer")):
        result = trace(tx(c, [out], Leaving("d", bad(kind), 9_000)))
        assert result == Blocked("t1", "mismatched_owner", f"output 0 isn't owned as a {kind} needs")
    assert isinstance(trace(tx(c, [to_exchange], Leaving("d", "deposit", 9_000))), Traced)
    assert isinstance(trace(tx(c, [to_wallet], Leaving("d", "transfer", 9_000))), Traced)


def test_every_group_of_identical_outputs_is_named() -> None:
    c = coin(
        frag("L1", 1_000),
        frag("L2", 1_000, 1),
        frag("L3", 2_000, 2),
        frag("L4", 1_500, 3),
        frag("L5", 600, 4),
    )
    outs = [
        Output(0, 2_000, PAY, event="s"),
        Output(3, 2_000, PAY, event="s"),
        Output(1, 1_000, b"\x01", event="s"),
        Output(2, 1_000, b"\x01", event="s"),
    ]
    result = trace(tx([c], outs, Leaving("s", "sell", 6_000)))
    assert result == Blocked("t1", "identical_outputs", "outputs 0, 1, 2, 3 would get different lots")


def test_block_details_name_the_inputs_and_outputs() -> None:
    shared = trace(
        tx(
            [coin(frag("L1", 5_000)), Input(None, 5_000, (), -1)],
            [Output(0, 9_000, CHANGE, account="w", kind="self_custody")],
        )
    )
    assert shared == Blocked("t1", "shared", "input 1 isn't the user's")
    outs = [
        Output(4, 3_000, PAY, event="a"),
        Output(1, 3_000, DEST, account="x", event="b", kind="custodial"),
    ]
    several = trace(tx([coin(frag("L1", 10_000))], outs, Leaving("a", "spend", 3_000)))
    assert several == Blocked("t1", "several_leaving_events", "events 'a', 'b' on outputs 1, 4")


def test_a_zero_value_coin_can_be_spent() -> None:
    empty = Input("w", 0, (), -1)
    result = traced(
        tx([empty, coin(frag("L1", 1_000))], [Output(0, 900, PAY, event="s")], Leaving("s", "sell", 900))
    )
    assert by_vout(result) == {0: [("L1", 900)]}


@pytest.mark.parametrize(
    ("inputs", "outputs", "leaving", "reason"),
    [
        (
            [Input(None, 10_000, (), -1)],
            [Output(0, 9_000, CHANGE, account="w", kind="self_custody")],
            None,
            "shared",
        ),
        (
            [coin(frag("L1", 10_000)), Input(None, 5_000, (), -1)],
            [Output(0, 14_000, CHANGE, account="w", kind="self_custody")],
            None,
            "shared",
        ),
        (
            [coin(frag("L1", 10_000), account="w2")],
            [Output(0, 9_000, CHANGE, account="w", kind="self_custody")],
            None,
            "several_accounts",
        ),
        (
            [coin(frag("L1", 10_000))],
            [
                Output(0, 4_000, PAY, event="a"),
                Output(1, 4_000, DEST, account="x", kind="custodial", event="b"),
            ],
            Leaving("a", "spend", 4_000),
            "several_leaving_events",
        ),
        ([coin(frag("L1", 10_000))], [Output(0, 9_000, PAY)], None, "unclassified_output"),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, DEST, account="w2", kind="self_custody")],
            None,
            "unclassified_output",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 6_000, PAY, event="s"), Output(1, 3_000, PAY)],
            Leaving("s", "sell", 6_000),
            "unclassified_output",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 6_000, PAY, event="s")],
            Leaving("s", "sell", 5_000),
            "amount_mismatch",
        ),
        ([coin(frag("L1", 10_000))], [Output(0, 0, b"\x6a")], None, "fee_only"),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, PAY, event="x")],
            Leaving("x", "transfer", 9_000),
            "mismatched_owner",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, DEST, account="w", kind="self_custody", event="x")],
            Leaving("x", "deposit", 9_000),
            "mismatched_owner",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, DEST, account="x", kind="custodial", event="s")],
            Leaving("s", "sell", 9_000),
            "mismatched_owner",
        ),
    ],
)
def test_unsupported_cases_block(
    inputs: list[Input], outputs: list[Output], leaving: Leaving | None, reason: str
) -> None:
    result = trace(tx(inputs, outputs, leaving))
    assert isinstance(result, Blocked)
    assert (result.txid, result.reason) == ("t1", reason)
    # A block, message included, doesn't depend on the order of the outputs.
    assert trace(tx(inputs, outputs[::-1], leaving)) == result


def test_a_block_names_every_output_involved_in_order() -> None:
    outs = [
        Output(5, 3_000, PAY),
        Output(2, 3_000, DEST),
        Output(7, 3_000, CHANGE, account="w", kind="self_custody"),
    ]
    expected = Blocked("t1", "unclassified_output", "outputs 2, 5 have no recorded event")
    assert trace(tx([coin(frag("L1", 10_000))], outs)) == expected
    assert trace(tx([coin(frag("L1", 10_000))], outs[::-1])) == expected


@pytest.mark.parametrize(
    ("inputs", "outputs", "leaving", "match"),
    [
        (
            [],
            [Output(0, 1, PAY)],
            None,
            "tx t1: the inputs and outputs must be tuples, with at least one input",
        ),
        (
            [Input("w", 10_000, (frag("L1", 9_000),), -1)],
            [Output(0, 9_000, CHANGE, account="w", kind="self_custody")],
            None,
            "tx t1: an input's lots don't add up to its value",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 11_000, CHANGE, account="w", kind="self_custody")],
            None,
            "tx t1: the outputs are worth more than the inputs",
        ),
        (
            [coin(frag("L1", 10_000))],
            [
                Output(0, 5_000, CHANGE, account="w", kind="self_custody"),
                Output(0, 1_000, CHANGE, account="w", kind="self_custody"),
            ],
            None,
            "tx t1: two outputs share a vout",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, PAY, event="s")],
            None,
            "tx t1: an output names an event that isn't its leaving event",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, CHANGE, account="w", kind="self_custody")],
            Leaving("s", "sell", 9_000),
            "tx t1: leaving event 's' pays no output",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, -1, CHANGE, account="w", kind="self_custody")],
            None,
            "tx t1: sats must be a positive whole number no larger than the supply",
        ),
        (
            [coin(frag("L1", 1), frag("L1", 2, 3))],
            [Output(0, 2, CHANGE, account="w", kind="self_custody")],
            None,
            "tx t1: lot 'L1' has parts with different dates or events",
        ),
        (
            [Input(None, 10_000, (frag("L1", 10_000),), -1)],
            [Output(0, 9_000, CHANGE, account="w", kind="self_custody")],
            None,
            "tx t1: an input the user doesn't own carries lots",
        ),
        (
            [coin(Fragment("L1", 10_000, datetime(2024, 1, 1), "e"))],
            [Output(0, 9_000, CHANGE, account="w", kind="self_custody")],
            None,
            "tx t1: a lot's date must be a timezone-aware UTC datetime",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, bad(0.0), b"\x6a"), Output(1, 9_000, CHANGE, account="w", kind="self_custody")],
            None,
            "tx t1: sats must be a positive whole number no larger than the supply",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, bad(False), b"\x6a"), Output(1, 9_000, CHANGE, account="w", kind="self_custody")],
            None,
            "tx t1: sats must be a positive whole number no larger than the supply",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(-1, 9_000, CHANGE, account="w", kind="self_custody")],
            None,
            "tx t1: a vout must be a whole number of 0 or more",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, bad("chg"), account="w", kind="self_custody")],
            None,
            "tx t1: an output's script must be bytes",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, PAY, event="s")],
            Leaving("s", bad("Sell"), 9_000),
            "tx t1: unknown leaving kind",
        ),
        (
            [bad(object())],
            [Output(0, 1, PAY)],
            None,
            "tx t1: an input must be an Input, its account a name or None",
        ),
        (
            [Input(bad(1), 10_000, (), -1)],
            [Output(0, 9_000, PAY)],
            None,
            "tx t1: an input must be an Input, its account a name or None",
        ),
        (
            [coin(Fragment("", 10_000, T0, "e"))],
            [Output(0, 9_000, CHANGE, account="w", kind="self_custody")],
            None,
            "tx t1: a lot fragment must be a Fragment with a lot and an event",
        ),
        (
            [coin(Fragment("L1", 10_000, T0, bad(None)))],
            [Output(0, 9_000, CHANGE, account="w", kind="self_custody")],
            None,
            "tx t1: a lot fragment must be a Fragment with a lot and an event",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, CHANGE, account="w")],
            None,
            "tx t1: an output of the user's has its account's kind, and only then",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, PAY, kind="custodial")],
            None,
            "tx t1: an output of the user's has its account's kind, and only then",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, PAY, event=bad(7))],
            None,
            "tx t1: an output must be an Output, its account and event names or None",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, PAY, account=bad(5), kind="custodial")],
            None,
            "tx t1: an output must be an Output, its account and event names or None",
        ),
        (
            [coin(frag("L1", 10_000))],
            [bad(object())],
            None,
            "tx t1: an output must be an Output, its account and event names or None",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, PAY, event="s")],
            bad(("s", "sell", 9_000)),
            "tx t1: the leaving event must be a Leaving with an id",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 0, b"\x6a", event="s"), Output(1, 9_000, PAY, event="s")],
            Leaving("s", "sell", 9_000),
            "tx t1: a zero-value output pays no event",
        ),
        (
            [coin(frag("L1", 10_000))],
            [Output(0, 9_000, PAY, event="s")],
            Leaving(bad(3), "sell", 9_000),
            "tx t1: the leaving event must be a Leaving with an id",
        ),
    ],
)
def test_inconsistent_input_raises(
    inputs: list[Input], outputs: list[Output], leaving: Leaving | None, match: str
) -> None:
    with pytest.raises(EngineError) as e:
        trace(tx(inputs, outputs, leaving))
    assert str(e.value) == match


def test_a_transaction_that_isnt_a_wallet_tx_raises() -> None:
    with pytest.raises(EngineError, match=r"^trace needs a WalletTx with a txid and an account$"):
        trace(bad("t1"))
    with pytest.raises(EngineError, match=r"^trace needs a WalletTx with a txid and an account$"):
        trace(WalletTx("t1", "", (coin(frag("L1", 1)),), ()))


def test_a_custodial_change_output_raises() -> None:
    # change is the wallet's own output, so it is self-custody; anything else is the caller's error
    with pytest.raises(EngineError, match="a change output is the wallet's own, so self-custody"):
        trace(tx([coin(frag("L1", 10_000))], [Output(0, 9_000, CHANGE, account="w", kind="custodial")]))


KINDS: list[LeavingKind] = ["sell", "spend", "gift_out", "deposit", "transfer"]


@st.composite
def wallet_txs(draw: st.DrawFn) -> WalletTx:
    n_lots = draw(st.integers(1, 5))
    fragments = [frag(f"L{i}", draw(st.integers(2, 10_000)), draw(st.integers(0, 3))) for i in range(n_lots)]
    if draw(st.booleans()):  # put part of the first lot on a second coin
        half = fragments[0].sats // 2
        first = fragments[0]
        fragments[0] = Fragment(first.lot, first.sats - half, first.entered, first.event)
        fragments.append(Fragment(first.lot, half, first.entered, first.event))
    split = draw(st.integers(1, len(fragments)))
    inputs = [coin(*fragments[:split]), *([coin(*fragments[split:])] if split < len(fragments) else [])]
    total = sum(f.sats for f in fragments)
    values = draw(st.lists(st.integers(1, total), min_size=1, max_size=4))
    if sum(values) > total:
        values = [total]
    kind = draw(st.sampled_from(KINDS))
    owner, owner_kind = {"deposit": ("x", "custodial"), "transfer": ("w2", "self_custody")}.get(
        kind, (None, None)
    )
    leaves = draw(st.lists(st.booleans(), min_size=len(values), max_size=len(values)))
    outputs = [
        Output(v, value, draw(st.sampled_from([PAY, DEST])), account=owner, event="e", kind=bad(owner_kind))
        if leave
        else Output(v, value, CHANGE, account="w", kind="self_custody")
        for v, (value, leave) in enumerate(zip(values, leaves, strict=True))
    ]
    if draw(st.booleans()):
        outputs.append(Output(len(outputs), 0, b"\x6a"))
    leaving_sats = sum(o.value for o in outputs if o.event)
    leaving = Leaving("e", kind, leaving_sats) if leaving_sats else None
    return tx(inputs, draw(st.permutations(outputs)), leaving)


def _shuffled(t: WalletTx, rnd: Any) -> WalletTx:
    outputs = list(t.outputs)
    rnd.shuffle(outputs)
    inputs = []
    for i in t.inputs:
        parts = list(i.fragments)
        rnd.shuffle(parts)
        inputs.append(Input(i.account, i.value, tuple(parts), i.vin))
    rnd.shuffle(inputs)
    return WalletTx(t.txid, t.account, tuple(inputs), tuple(outputs), t.leaving)


@settings(max_examples=300, deadline=None)
@given(wallet_txs(), st.randoms())
def test_the_order_of_outputs_inputs_and_lots_never_changes_the_result(t: WalletTx, rnd: Any) -> None:
    assert trace(t) == trace(_shuffled(t, rnd))


@settings(max_examples=300, deadline=None)
@given(wallet_txs(), st.randoms(), st.sampled_from([None, "w2"]))
def test_a_foreign_input_blocks_whatever_the_order(t: WalletTx, rnd: Any, owner: str | None) -> None:
    foreign = Input(owner, 1_000, () if owner is None else (frag("F1", 1_000),), len(t.inputs))
    with_foreign = WalletTx(t.txid, t.account, (*t.inputs, foreign), t.outputs, t.leaving)
    result = trace(with_foreign)
    assert isinstance(result, Blocked)
    assert result.reason == ("shared" if owner is None else "several_accounts")
    assert trace(_shuffled(with_foreign, rnd)) == result  # inputs are named by vin, not position


@settings(max_examples=300, deadline=None)
@given(wallet_txs())
def test_every_output_holds_its_value_and_nothing_is_lost(t: WalletTx) -> None:
    result = trace(t)
    paid = [o for o in t.outputs if o.value > 0]
    if isinstance(result, Blocked):
        assert result.reason in {"identical_outputs", "fee_only"}
        if result.reason == "identical_outputs":
            keys = [(o.value, o.script) for o in paid]
            assert len(set(keys)) < len(keys)
        return
    # Lots leave oldest first: the leaving outputs (canonical order), then the fee, then the change.
    order = sorted((o for o in paid if o.event), key=lambda o: (-o.value, o.script))
    order_change = sorted((o for o in paid if not o.event), key=lambda o: (-o.value, o.script))
    held = dict(result.outputs)
    taken = (
        [f for o in order for f in held[o.vout]]
        + list(result.fee)
        + [f for o in order_change for f in held[o.vout]]
    )
    assert [f.lot for f in taken] == sorted((f.lot for f in taken), key=lambda lot: (_entered(t, lot), lot))
    values = {o.vout: o.value for o in t.outputs}
    for vout, parts in result.outputs:
        assert sum(f.sats for f in parts) == values[vout]
    spent: dict[str, int] = {}
    for i in t.inputs:
        for f in i.fragments:
            spent[f.lot] = spent.get(f.lot, 0) + f.sats
    out: dict[str, int] = {}
    for _, parts in result.outputs:
        for f in parts:
            out[f.lot] = out.get(f.lot, 0) + f.sats
    for f in result.fee:
        out[f.lot] = out.get(f.lot, 0) + f.sats
    assert out == spent
    carried = t.leaving is None or t.leaving.kind in ("deposit", "transfer")
    assert bool(result.carries) == (bool(result.fee) and carried)
    if result.carries:
        assert [(c.lot, c.sats) for c in result.carries] == lots(result.fee)
        destination = [o.vout for o in (order if order else order_change)]
        for c in result.carries:
            holding = [v for v in destination if any(f.lot == c.lot for f in held[v])]
            # the first destination holding the fee's lot takes it, else the first's oldest fragment
            assert (c.vout, c.onto) == (
                (holding[0], c.lot) if holding else (destination[0], held[destination[0]][0].lot)
            )


def _entered(t: WalletTx, lot: str) -> tuple[datetime, str]:
    f = next(f for i in t.inputs for f in i.fragments if f.lot == lot)
    return (f.entered, f.event)


def test_a_deposit_pays_only_its_own_account() -> None:
    # #280: one deposit, its outputs to two of the user's exchange accounts: only the event's account fits
    outs = [
        Output(0, 6_000, DEST, account="x", kind="custodial", event="d"),
        Output(1, 3_000, PAY, account="y", kind="custodial", event="d"),
    ]
    result = trace(tx([coin(frag("L1", 10_000))], outs, Leaving("d", "deposit", 9_000, account="x")))
    assert result == Blocked("t1", "mismatched_owner", "output 1 isn't owned as a deposit needs")


def test_a_coin_spent_twice_raises() -> None:
    with pytest.raises(EngineError, match="vins must be 0 to 1, each once"):
        trace(
            tx(
                [coin(frag("L1", 5_000), vin=0), coin(frag("L2", 5_000), vin=0)],
                [Output(0, 9_000, CHANGE, account="w", kind="self_custody")],
            )
        )


def test_block_messages_name_inputs_by_vin_whatever_their_order() -> None:
    inputs = [coin(frag("L1", 5_000), vin=0), Input(None, 5_000, (), 2), Input(None, 1_000, (), 1)]
    outs = [Output(0, 10_000, CHANGE, account="w", kind="self_custody")]
    blocked = trace(tx(inputs, outs))
    assert blocked == Blocked("t1", "shared", "inputs 1, 2 aren't the user's")
    assert trace(tx(inputs[::-1], outs[::-1])) == blocked


CARRIED_TO: dict[str, tuple[str, Any]] = {"deposit": ("x", "custodial"), "transfer": ("w2", "self_custody")}


@pytest.mark.parametrize(
    ("kind", "account", "match"),
    [
        ("sell", "x", "goes to nobody the user records"),
        ("gift_out", "w2", "goes to nobody the user records"),
        ("deposit", "w", "names the one other account"),  # the wallet itself
        ("deposit", None, "names the one other account"),
        ("transfer", "", "names the one other account"),
        ("transfer", 5, "names the one other account"),
    ],
)
def test_a_leaving_events_account_is_checked(kind: Any, account: Any, match: str) -> None:
    # each output is consistent on its own, so only the event's account can raise
    to, to_kind = CARRIED_TO.get(kind, (None, None))
    out = Output(0, 9_000, PAY, account=to, kind=to_kind, event="e")
    t = WalletTx(
        "t1", "w", (coin(frag("L1", 10_000), vin=0),), (out,), Leaving("e", kind, 9_000, account=account)
    )
    with pytest.raises(EngineError, match=match):
        trace(t)


@pytest.mark.parametrize("vins", [(-1,), (True,), ("0",), (1,), (0, 2), (1, 1)])
def test_vins_are_the_inputs_indexes(vins: tuple[Any, ...]) -> None:
    inputs = tuple(Input("w", 1_000, (frag(f"L{n}", 1_000, n),), v) for n, v in enumerate(vins))
    out = Output(0, 900 * len(vins), CHANGE, account="w", kind="self_custody")
    with pytest.raises(EngineError, match="vin"):
        trace(WalletTx("t1", "w", inputs, (out,), None))


def test_each_kind_of_ambiguity_names_its_own_outputs() -> None:
    # outputs 0 and 1 get different lots (L1, L2); outputs 2 and 3 the same lot, L3, but L3's fee basis
    # would go to whichever comes first
    c = coin(frag("L1", 3_000), frag("L2", 3_000, 1), frag("L3", 2_100, 2))
    outs = [
        Output(v, 3_000 if v < 2 else 1_000, DEST, account="x", kind="custodial", event="d") for v in range(4)
    ]
    blocked = trace(tx([c], outs, Leaving("d", "deposit", 8_000)))
    detail = "outputs 0, 1 would get different lots; outputs 2, 3 would get different basis from the fee"
    assert blocked == Blocked("t1", "identical_outputs", detail)


def test_an_output_naming_another_event_raises() -> None:
    with pytest.raises(EngineError, match="isn't its leaving event"):
        trace(tx([coin(frag("L1", 10_000))], [Output(0, 9_000, PAY, event="s")], Leaving("t", "sell", 9_000)))
