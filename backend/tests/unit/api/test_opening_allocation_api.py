"""The 2025 opening allocation through the API (PLAN §2 `opening_allocation_2025`; ADR 0008 §6; THREAT_MODEL
T-403, T-508, T-509): entered as an event, listed with its lots, and shown in the audit trail with the
lots it replaced and its warnings, or blocking the reports. Synthetic data only."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from .asgi import call
from .test_reports_api import EXCHANGE_SCRIPT, ROUTES, World

LOTS: list[dict[str, Any]] = [
    {"sats": 600, "basis": "4.00", "acquired": "2020-06-01"},
    {"sats": 400, "basis": "6.00", "acquired": "2022-06-01", "received": "2023-01-01", "loss_basis": "5.00"},
]


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = World(tmp_path)
    yield w
    w.db.close()


def opening(world: World, at: str, lots: list[dict[str, Any]] | None = None, **kw: Any) -> int:
    lots = LOTS if lots is None else lots
    usd = str(sum((Decimal(p["basis"]) for p in lots), Decimal("0.00")))
    return world.add(
        "opening_allocation_2025",
        world.exchange,
        at,
        sum(p["sats"] for p in lots),
        usd=usd,
        method=kw.pop("method", "per-wallet allocation of unused basis"),
        lots=lots,
        **kw,
    )


def test_an_opening_allocation_is_entered_and_listed_with_its_lots(world: World) -> None:
    event = opening(world, "2025-01-03T12:00:00Z")
    (listed,) = world.get("/api/events").json()["events"]
    assert (listed["id"], listed["kind"], listed["sats"], listed["usd"], listed["method"]) == (
        event,
        "opening_allocation_2025",
        1_000,
        "10.00",
        "per-wallet allocation of unused basis",
    )
    assert listed["lots"] == [
        {
            "lot": f"{event}@1",
            "sats": 600,
            "basis": "4.00",
            "acquired": "2020-06-01",
            "always_long": False,
            "received": None,
            "loss_basis": None,
        },
        {
            "lot": f"{event}@2",
            "sats": 400,
            "basis": "6.00",
            "acquired": "2022-06-01",
            "always_long": False,
            "received": "2023-01-01",
            "loss_basis": "5.00",
        },
    ]
    buy = world.add("buy", world.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    assert next(e for e in world.get("/api/events").json()["events"] if e["id"] == buy)["lots"] == []


@pytest.mark.parametrize(
    "change",
    [
        {"method": None},  # it states its method
        {"lots": []},  # and has lots
        {"usd": "10.01"},  # adding up to its basis
        {"sats": 999},  # and sats
        {
            "lots": [{**LOTS[0], "acquired": "2025-01-01"}],
            "sats": 600,
            "usd": "4.00",
        },  # each from before 2025
        {"lots": [{**LOTS[0], "acquired": 20200601}], "sats": 600, "usd": "4.00"},  # a date as ISO text only
        {"lots": [{**LOTS[0], "basis": "4.001"}], "sats": 600, "usd": "4.00"},  # in exact cents
        {"lots": [{**LOTS[0], "colour": "red"}], "sats": 600, "usd": "4.00"},  # nothing else
    ],
)
def test_a_malformed_opening_allocation_is_refused(world: World, change: dict[str, Any]) -> None:
    body = {
        "kind": "opening_allocation_2025",
        "account": world.exchange,
        "at": "2025-01-03T12:00:00Z",
        "sats": 1_000,
        "usd": "10.00",
        "method": "by wallet",
        "lots": LOTS,
    } | change
    reply = call(world.app, "POST", "/api/events", headers=world.auth, json_body=body)
    assert reply.status == 422, reply.body
    assert world.get("/api/events").json()["events"] == []


def test_a_buy_states_no_method_or_lots(world: World) -> None:
    for extra in ({"method": "fifo"}, {"lots": LOTS}):
        body = {
            "kind": "buy",
            "account": world.exchange,
            "at": "2024-01-02T12:00:00Z",
            "sats": 10,
            "usd": "1.00",
        }
        reply = call(world.app, "POST", "/api/events", headers=world.auth, json_body=body | extra)
        assert reply.status == 422, reply.body


def test_the_audit_trail_shows_the_lots_it_replaced_and_made_adr0008(world: World) -> None:
    buy = world.add("buy", world.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    event = opening(world, "2025-01-03T12:00:00Z")
    world.add("sell", world.exchange, "2025-03-01T12:00:00Z", 400, usd="30.00")
    out = world.get("/api/reports/audit-trail?year=2025").json()
    assert "blocked" not in out
    allocated, sold = out["movements"]
    assert (allocated["kind"], allocated["event"], allocated["on"], allocated["recorded_at"]) == (
        "opening_allocation",
        event,
        "2025-01-01",  # it runs on 2025-01-01, recorded when the user made it
        "2025-01-03T12:00:00+00:00",
    )
    assert "method" not in allocated["lots"][0]  # the stated method is the events list's (T-403)
    assert [(p["lot"], p["sats"], p["basis"], p["loss_basis"]) for p in allocated["lots"]] == [
        (f"{event}@1", 600, "4.00", None),
        (f"{event}@2", 400, "6.00", "5.00"),
    ]
    ((replaced),) = allocated["replaced"]
    assert (replaced["lot"], replaced["sats"], replaced["basis"], replaced["acquired"]) == (
        str(buy),
        1_000,
        "10.00",
        "2024-01-02",
    )
    ((part),) = sold["allocations"]
    # the account is automatic: FIFO by date takes the earliest allocated lot (a choice of `<id>@<n>` is
    # test_ledger.py's)
    assert (part["lot"], part["basis"]) == (f"{event}@1", "2.67")
    assert out["opening_late"] == []
    # the lots allocated carry other dates than the one replaced: a warning, used all the same
    assert {(d["acquired"], d["allocated_sats"], d["replaced_sats"]) for d in out["opening_differs"]} == {
        ("2020-06-01", 600, 0),
        ("2022-06-01", 400, 0),
        ("2024-01-02", 0, 1_000),
    }
    assert {(d["gift"], d["unknown"], d["fifo"]) for d in out["opening_differs"]} == {
        (False, False, "2020-06-01"),
        (True, False, "2023-01-01"),  # a gift reaches the user when received
        (False, False, "2024-01-02"),
    }
    form = world.get("/api/reports/8949?year=2025").json()
    assert "blocked" not in form


def test_an_allocation_made_after_the_first_2025_sale_is_late_t508(world: World) -> None:
    world.add("buy", world.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    sale = world.add("sell", world.exchange, "2025-03-01T12:00:00Z", 400, usd="30.00")
    event = opening(world, "2025-03-02T12:00:00Z")
    (late,) = world.get("/api/reports/audit-trail?year=2025").json()["opening_late"]
    assert (late["event"], late["recorded_at"], late["first"]) == (event, "2025-03-02T12:00:00+00:00", sale)
    assert late["deadline"].startswith("2025-03-01")
    # every report carries it, as a stale choice's warning (T-508, #556); holdings before the sale too, as
    # whether the allocation was late depends on the sale
    for route in (*ROUTES, "/api/reports/holdings?as_of=2025-02-01"):
        assert world.get(route).json()["opening_late"] == [late], route


def test_a_late_allocation_is_warned_of_on_a_blocked_report_too_t508(world: World) -> None:
    """Lateness needs no figures, so a blocked report shows it, as a stale choice's warning: the user
    re-entering an allocation to clear a block learns it is late now."""
    world.add("buy", world.exchange, "2024-01-02T12:00:00Z", 500, usd="10.00")
    sale = world.add("sell", world.exchange, "2025-03-01T12:00:00Z", 100, usd="3.00")
    event = opening(world, "2025-03-02T12:00:00Z")  # 1,000 sats of the 500 held: blocks
    for route in ROUTES:
        out = world.get(route).json()
        assert {"kind": "opening_mismatch", "event": event, "held": 500, "allocated": 1_000} in out["blocked"]
        assert [(w["event"], w["first"]) for w in out["opening_late"]] == [(event, sale)], route


def test_a_timely_allocation_warns_on_no_report_t508(world: World) -> None:
    world.add("buy", world.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    opening(world, "2025-01-03T12:00:00Z")
    world.add("sell", world.exchange, "2025-03-01T12:00:00Z", 400, usd="30.00")
    for route in ROUTES:
        assert world.get(route).json()["opening_late"] == [], route


def test_allocating_fewer_sats_than_the_account_held_blocks_every_report_on_its_placeholder_t509(
    world: World,
) -> None:
    world.add("buy", world.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    event = opening(world, "2025-01-03T12:00:00Z", [{**LOTS[0], "basis": "10.00"}])  # 600 of the 1,000 sats
    for route in ROUTES:
        reply = world.get(route).json()
        assert {"kind": "unknown_basis", "lot": f"{event}@@placeholder"} in reply["blocked"], route


def test_an_allocation_is_corrected_and_removed_through_the_api(world: World) -> None:
    world.add("buy", world.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    event = opening(world, "2025-01-03T12:00:00Z")
    lots = [{**LOTS[0], "sats": 1_000, "basis": "10.00"}]
    body = {
        "kind": "opening_allocation_2025",
        "account": world.exchange,
        "at": "2025-01-04T12:00:00Z",
        "sats": 1_000,
        "usd": "10.00",
        "method": "one lot",
        "lots": lots,
    }
    reply = call(
        world.app, "POST", "/api/events/update", headers=world.auth, json_body={"id": event, "event": body}
    )
    assert reply.status == 200, reply.body
    (listed,) = [e for e in world.get("/api/events").json()["events"] if e["id"] == event]
    assert (listed["method"], [p["lot"] for p in listed["lots"]]) == ("one lot", [f"{event}@1"])
    trail = world.get("/api/reports/audit-trail?year=2025").json()
    assert trail["opening_differs"][0]["allocated_sats"] == 1_000
    reply = call(world.app, "POST", "/api/events/remove", headers=world.auth, json_body={"id": event})
    assert reply.status == 200, reply.body
    trail = world.get("/api/reports/audit-trail?year=2025").json()
    assert [m["kind"] for m in trail["movements"]] == [] and trail["opening_differs"] == []


def test_holdings_before_2025_leave_out_an_allocation_attested_in_2024(world: World) -> None:
    world.add("buy", world.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    opening(world, "2024-12-30T12:00:00Z")  # attested before 2025, it applies on 2025-01-01
    out = world.get("/api/reports/holdings?as_of=2024-12-31").json()
    assert [(r["sats"], r["basis"], r["acquired"]) for r in out["rows"]] == [(1_000, "10.00", "2024-01-02")]
    assert out["opening_late"] == []  # made before any 2025 disposal (the run of every event decides)
    rows = world.get("/api/reports/holdings?as_of=2025-01-01").json()["rows"]
    assert sorted(r["acquired"] for r in rows) == ["2020-06-01", "2022-06-01"]


def test_allocating_more_sats_than_the_account_held_blocks_every_report_t509(world: World) -> None:
    world.add("buy", world.exchange, "2024-01-02T12:00:00Z", 500, usd="10.00")
    event = opening(world, "2025-01-03T12:00:00Z")
    for route in ROUTES:
        reply = world.get(route)
        assert reply.status == 200, (route, reply.body)
        assert {"kind": "opening_mismatch", "event": event, "held": 500, "allocated": 1_000} in reply.json()[
            "blocked"
        ], route


def test_allocating_more_basis_than_was_replaced_blocks_every_report(world: World) -> None:
    world.add("buy", world.exchange, "2024-01-02T12:00:00Z", 1_000, usd="9.00")
    opening(world, "2025-01-03T12:00:00Z")
    for route in ROUTES:
        assert {
            "kind": "opening_basis_added",
            "allocated": "10.00",
            "replaced": "9.00",
            "allocated_loss_side": "9.00",
            "replaced_loss_side": "9.00",
        } in world.get(route).json()["blocked"], route


def test_a_coin_traced_wallet_s_allocation_blocks_as_not_supported_yet_adr0041(world: World) -> None:
    """Not as a spend without a txid, whose remedy (enter the txid) storage would refuse."""
    world.buy("2024-01-02T12:00:00+00:00", 1_000, "10.00")
    lots = [{"sats": 1_000, "basis": "10.00", "acquired": "2024-01-02"}]
    body = {"usd": "10.00", "method": "by wallet", "lots": lots}
    event = world.add("opening_allocation_2025", world.wallet, "2025-01-03T12:00:00Z", 1_000, **body)
    for route in ROUTES:
        blocked = world.get(route).json()["blocked"]
        assert {"kind": "untraced", "event": event, "reason": "opening_allocation"} in blocked, route
        assert not any(b.get("reason") in ("no_txid", "no_transaction") for b in blocked), (route, blocked)


def test_a_chain_event_at_its_attested_moment_doesn_t_cross_it_adr0046(world: World) -> None:
    """It runs on 2025-01-01, so a deposit into its account at the moment the user attests to (or a
    moment pushed past it) passes no event of that account."""
    world.add("buy", world.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    _, coin = world.buy("2024-03-01T12:00:00+00:00", 500, "5.00")
    sent = world.spend_tx("2025-02-01T12:00:00+00:00", [coin], 500, to=EXCHANGE_SCRIPT)
    world.add("deposit", world.wallet, "2025-02-01T12:00:00Z", 500, to=world.exchange, txid=sent)
    lots = [{"sats": 1_000, "basis": "10.00", "acquired": "2024-01-02"}]
    body = {"usd": "10.00", "method": "by account", "lots": lots}
    event = world.add("opening_allocation_2025", world.exchange, "2025-02-01T12:00:00Z", 1_000, **body)
    out = world.get("/api/reports/audit-trail?year=2025").json()
    assert "blocked" not in out, out.get("blocked")
    (late,) = out["opening_late"]  # made at the deposit's moment, not before it (T-508)
    assert late["event"] == event
