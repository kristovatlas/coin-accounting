"""The reports' refusals, word for word, and their edges (PLAN §8; ADR 0011, ADR 0021, ADR 0041, ADR 0044;
T-503, T-509, T-510): the covered-coin date, the txid shape, a received coin's txid and the rule set's
messages. Synthetic data and hand-worked figures only."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from coinacct.tax.engine import (
    Acquisition,
    Disposal,
    EngineError,
    Event,
    Pick,
    Received,
    Wallet,
    run,
)
from coinacct.tax.reports import (
    AuditTrail,
    Form8949,
    Sale,
    audit_trail,
    form_8949,
    holdings,
    income_summary,
    year_summary,
)
from coinacct.tax.rules import box, rules_for

D = Decimal
CHOSEN = datetime(2025, 2, 15, 12, tzinfo=UTC)


def noon(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 12, tzinfo=UTC)


def exactly(message: str) -> str:
    """A `match` pattern for the whole message, word for word."""
    return f"^{re.escape(message)}$"


BOUGHT: list[Event] = [
    Acquisition("b1", "x", date(2025, 1, 1), "buy", 1_000, D("10.00")),
    Disposal("s1", "x", date(2025, 3, 1), noon(date(2025, 3, 1)), "sell", 500, D("8.00")),
]


# --- Form 8949 ---------------------------------------------------------------------------------------


def test_a_lot_bought_on_the_first_covered_day_is_covered_t510() -> None:
    # Treas. Reg. §1.6045-1(a)(15)(i)(J): a digital asset bought from 2026-01-01 is covered, that day
    # included, so a 1099-DA that reports basis puts its sale in G (ADR 0011); a day earlier is H
    events: list[Event] = [
        Acquisition("eve", "x", date(2025, 12, 31), "buy", 1_000, D("10.00")),
        Acquisition("day1", "x", date(2026, 1, 1), "buy", 1_000, D("20.00")),
        Disposal("s", "x", date(2026, 3, 1), noon(date(2026, 3, 1)), "sell", 2_000, D("40.00")),
    ]
    form = form_8949(run(events), {"s": Sale("exchange", True, basis_reported=True)}, 2026, blocking=())
    assert isinstance(form, Form8949)
    assert {(r.lot, r.box) for r in form.rows} == {("day1", "G"), ("eve", "H")}


@pytest.mark.parametrize("blocking", ["x", iter(())])
def test_every_report_refuses_a_blocking_that_isnt_a_list_or_tuple(blocking: Any) -> None:
    message = exactly("blocking is a list or tuple of the caller's blocking conditions")
    with pytest.raises(EngineError, match=message):
        form_8949(run([]), {}, 2025, blocking=blocking)
    with pytest.raises(EngineError, match=message):
        year_summary([], run([]), 2025, blocking=blocking)


# --- income and holdings -------------------------------------------------------------------------------


def test_the_income_summarys_sources_are_checked_word_for_word() -> None:
    events: list[Event] = [Acquisition("pay", "w", date(2025, 1, 1), "income", 1, D("1.00"))]
    with pytest.raises(
        EngineError, match=exactly("sources maps income events to the names of who paid them")
    ):
        income_summary(events, run(events), 2025, blocking=(), sources={"pay": ""})


def test_an_income_fmv_that_isnt_cents_is_refused_naming_its_event() -> None:
    # the engine refuses such an FMV; a result that carries one anyway is refused by the report too,
    # which names the event whose figure it is
    pay = Acquisition("pay", "w", date(2025, 1, 1), "income", 1, D("1.001"))
    forged = replace(run([]), events=(pay,))
    with pytest.raises(EngineError, match=exactly("pay: a USD amount has at most two fractional digits")):
        income_summary([pay], forged, 2025, blocking=())


def test_a_result_of_other_events_is_refused_word_for_word() -> None:
    with pytest.raises(
        EngineError, match=exactly("result is the engine's run of these events: it took others")
    ):
        year_summary(BOUGHT, run(BOUGHT[:1]), 2025, blocking=())


def test_holdings_refuse_a_moment_for_a_date() -> None:
    with pytest.raises(EngineError, match=exactly("holdings are as of a date")):
        holdings(BOUGHT, run(BOUGHT), run(BOUGHT), noon(date(2025, 4, 1)), blocking=())


@pytest.mark.parametrize(
    ("price", "message"),
    [
        ("0.00", "the price: a BTC price is at least a cent"),
        ("-1.00", "the price: a USD amount can't be negative here"),
        ("0.001", "the price: a USD amount has at most two fractional digits"),
    ],
)
def test_a_bad_price_is_refused_word_for_word(price: str, message: str) -> None:
    with pytest.raises(EngineError, match=exactly(message)):
        holdings([], run([]), run([]), date(2025, 1, 1), D(price), blocking=())


# --- the audit trail's caller inputs ------------------------------------------------------------------


def trail(events: list[Event], **kw: Any) -> AuditTrail:
    out = audit_trail(events, run(events, wallets=kw.pop("wallets", None)), 2025, blocking=(), **kw)
    assert isinstance(out, AuditTrail)
    return out


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        (
            {"stale": ["s1"], "dropped": {"s1": ((), CHOSEN)}},
            "dropped maps stale events to their picks and when they were made",
        ),
        ({"standing": {"x": "lifo"}}, "standing maps accounts to their standing method, FIFO"),
        ({"txids": {"s1": "XX" * 32}}, "txids maps events to their txids, 64 lowercase hex digits"),
        (
            {"txids": {"s1": "0123456789abcdeg" * 4}},
            "txids maps events to their txids, 64 lowercase hex digits",
        ),
        (
            {"automatic": ["b1"]},
            "event 'b1': a choice automatic mode didn't use is a disposal's or transfer's, taking FIFO,"
            " and not a stale one",
        ),
    ],
)
def test_the_audit_trails_caller_inputs_are_refused_word_for_word(kw: dict[str, Any], message: str) -> None:
    with pytest.raises(EngineError, match=exactly(message)):
        trail(BOUGHT, **kw)


def test_a_txid_may_use_every_hex_digit_t503() -> None:
    txid = "0123456789abcdef" * 4  # all sixteen digits: a txid is any 64 lowercase hex digits
    out = trail(BOUGHT, txids={"s1": txid}, stale=["s1"], dropped={"s1": ((Pick("b1", 500),), CHOSEN)})
    assert {m.event.id: m.txid for m in out.movements} == {"b1": None, "s1": txid}


def test_a_received_coin_carries_the_txid_the_caller_gives_t503() -> None:
    # a coin received into a wallet before its tracking start draws its lots from the pool (ADR 0041 §4):
    # an event of its own, with its own transaction
    wallets = {"w": Wallet(datetime(2025, 6, 1, tzinfo=UTC))}
    events: list[Event] = [
        Acquisition("P1", "w", date(2024, 1, 1), "buy", 1_000, D("12.00")),
        Received("r1", "w", date(2025, 2, 1), noon(date(2025, 2, 1)), "a:0", 600),
        Received("r2", "w", date(2025, 2, 2), noon(date(2025, 2, 2)), "b:0", 400),
    ]
    out = trail(events, wallets=wallets, txids={"r1": "ab" * 32})
    assert [(m.event.id, m.kind, m.txid) for m in out.movements] == [
        ("r1", "received", "ab" * 32),
        ("r2", "received", None),
    ]


# --- the rule set ------------------------------------------------------------------------------------


def test_the_rule_set_refuses_word_for_word() -> None:
    with pytest.raises(
        EngineError,
        match=exactly(
            "a tax year is a whole number from 2013 to 2026 (other years' rules aren't in the app)"
        ),
    ):
        rules_for(2027)
    with pytest.raises(EngineError, match=exactly("basis is reported only on a form that reports the sale")):
        box(2025, False, False, True)
    with pytest.raises(
        EngineError, match=exactly("a 1099-DA reports basis only for covered coins, bought from 2026")
    ):
        box(2025, False, True, True)
