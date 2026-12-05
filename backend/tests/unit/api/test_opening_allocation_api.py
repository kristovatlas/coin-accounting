"""The 2025 opening allocation through the API (PLAN §2 `opening_allocation_2025`; ADR 0008 §6; THREAT_MODEL
T-403, T-508, T-509): entered as an event, listed with its lots, and shown in the audit trail with the
lots it replaced and its warnings, or blocking the reports. Synthetic data only."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from coinacct.domain.chain import Outpoint, TxIn, TxOut
from coinacct.storage import chain_cache, tracing

from .asgi import call
from .test_reports_api import EXCHANGE_SCRIPT, KEYHASH, NOW, ROUTES, STRANGER, TIP, WALLET_SCRIPT, World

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
    ("change", "error"),
    [
        ({"method": None}, "an opening allocation states the method used"),  # it states its method
        ({"lots": []}, "an opening allocation has 1 to 1000 lots"),  # and has lots
        ({"usd": "10.01"}, "an opening allocation's basis is its lots' basis"),  # adding up to its basis
        ({"sats": 999}, "an opening allocation's sats are its lots' sats"),  # and sats
        (  # each from before 2025
            {"lots": [{**LOTS[0], "acquired": "2025-01-01"}], "sats": 600, "usd": "4.00"},
            "a lot's date is from the genesis block to 2024-12-31",
        ),
        (  # a date as ISO text only
            {"lots": [{**LOTS[0], "acquired": 20200601}], "sats": 600, "usd": "4.00"},
            "invalid request",
        ),
        (  # in exact cents
            {"lots": [{**LOTS[0], "basis": "4.001"}], "sats": 600, "usd": "4.00"},
            "invalid request",
        ),
        ({"lots": [{**LOTS[0], "colour": "red"}]}, "invalid request"),  # nothing else
    ],
)
def test_a_malformed_opening_allocation_is_refused(world: World, change: dict[str, Any], error: str) -> None:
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
    assert reply.json() == {"error": error}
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
        assert reply.json() == {"error": "only an opening allocation states a method and has lots"}
    assert world.get("/api/events").json()["events"] == []  # nothing was stored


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


def test_allocating_more_sats_than_the_account_held_blocks_every_report_t509(world: World) -> None:
    world.add("buy", world.exchange, "2024-01-02T12:00:00Z", 500, usd="10.00")
    event = opening(world, "2025-01-03T12:00:00Z")
    for route in ROUTES:
        reply = world.get(route)
        assert reply.status == 200, (route, reply.body)
        assert {
            "kind": "opening_mismatch",
            "event": event,
            "held": 500,
            "allocated": 1_000,
            "linked": 0,
        } in reply.json()["blocked"], route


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


def test_a_coin_traced_wallet_s_allocation_can_t_replace_its_linked_coins_adr0041(world: World) -> None:
    """The wallet's only coin traces back to a link (the buy's): its lots are kept (ADR 0041 §5), so the
    allocation has nothing to replace and blocks as a mismatch that names the linked sats. Not as a
    spend without a txid, whose remedy (enter the txid) storage would refuse."""
    world.buy("2024-01-02T12:00:00+00:00", 1_000, "10.00")
    lots = [{"sats": 1_000, "basis": "10.00", "acquired": "2024-01-02"}]
    body = {"usd": "10.00", "method": "by wallet", "lots": lots}
    event = world.add("opening_allocation_2025", world.wallet, "2025-01-03T12:00:00Z", 1_000, **body)
    for route in ROUTES:
        blocked = world.get(route).json()["blocked"]
        mismatch = {
            "kind": "opening_mismatch",
            "event": event,
            "held": 0,
            "allocated": 1_000,
            "linked": 1_000,
        }
        assert mismatch in blocked, (route, blocked)
        assert not any(
            b.get("reason") in ("no_txid", "no_transaction", "opening_allocation") for b in blocked
        )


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


def _received(world: World, at: str, *values: int) -> str:
    """A transaction from outside paying the wallet `values`, as the chain sync records it: its txid."""
    source = TxIn(
        Outpoint(f"{997:064x}", world._txs), 0xFFFFFFFD, TxOut(sum(values) + 1_000, STRANGER, KEYHASH)
    )
    tx = world._tx(at, [source], [TxOut(v, WALLET_SCRIPT, KEYHASH) for v in values])
    height = 100 + int(tx.txid, 16)
    rows = [
        chain_cache.Activity("receive", WALLET_SCRIPT, tx.txid, vout, v, tx.blockhash or "", height)
        for vout, v in enumerate(values)
    ]
    chain_cache.put_activity(world.db, rows, TIP)
    return tx.txid


def traced_opening(world: World) -> tuple[int, int, int, str, str]:
    """A coin-traced wallet tracked from 2025-06-01. Before 2025: a buy (1,000 sats, $10) with 400 sats
    linked to its coin and 600 in the pool, then a second buy (300 sats, $9) with no link; a coin from
    outside (600) arrives in March and draws the first buy's 600, oldest first. The 2025 opening
    allocation (900 sats, $15) replaces the drawn 600 (a part of the first buy) and the second buy's 300
    in the pool, keeps the linked 400, and fills the received coin with its older lot; its newer one
    takes the pool's place. The two buys, the allocation, and the linked and received coins' outpoints."""
    tracing.set_tracking_start(world.db, world.wallet, datetime(2025, 6, 1, tzinfo=UTC), at=NOW)
    first = world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    linked = world.coin(first, "2024-01-02T12:00:00+00:00", 400)
    second = world.add("buy", world.wallet, "2024-02-01T12:00:00Z", 300, usd="9.00")
    received = _received(world, "2024-03-01T12:00:00+00:00", 600)
    lots = [
        {"sats": 300, "basis": "9.00", "acquired": "2023-01-01"},
        {"sats": 600, "basis": "6.00", "acquired": "2022-01-01"},
    ]
    body = {"usd": "15.00", "method": "by the wallet's coins", "lots": lots}
    event = world.add("opening_allocation_2025", world.wallet, "2025-01-03T12:00:00Z", 900, **body)
    assert linked.prevout is not None
    return first, second, event, f"{linked.prevout.txid}:0", f"{received}:0"


def test_a_traced_allocation_replaces_the_drawn_fragment_and_the_pool_and_fills_the_coin_adr0041(
    world: World,
) -> None:
    """The audit trail shows the lots it replaced (the first buy's drawn 600 of its 1,000, at their share
    of its basis, and the second buy's 300 in the pool) and the lots it made; the reports aren't blocked,
    and the holdings (the sell planner's coins) show the older allocated lot on the received coin, the
    linked coin's lot kept, and the newer allocated lot in the pool (T-509)."""
    first, second, event, linked, received = traced_opening(world)
    for route in ROUTES:
        reply = world.get(route)
        assert reply.status == 200, (route, reply.body)
        assert "blocked" not in reply.json(), (route, reply.json().get("blocked"))
    out = world.get("/api/reports/audit-trail?year=2025").json()
    (allocated,) = [m for m in out["movements"] if m["kind"] == "opening_allocation"]
    assert allocated["event"] == event
    assert [(p["lot"], p["sats"], p["basis"], p["acquired"]) for p in allocated["replaced"]] == [
        (str(first), 600, "6.00", "2024-01-02"),  # a fragment: the linked 400 stay
        (str(second), 300, "9.00", "2024-02-01"),
    ]
    assert [(p["lot"], p["sats"], p["basis"], p["acquired"]) for p in allocated["lots"]] == [
        (f"{event}@1", 300, "9.00", "2023-01-01"),
        (f"{event}@2", 600, "6.00", "2022-01-01"),
    ]
    assert out["pool"] == [{"account": world.wallet, "lot": f"{event}@1", "sats": 300}]
    holdings = world.get("/api/reports/holdings?as_of=2025-12-31").json()
    assert [(c["outpoint"], c["lot"], c["sats"], c["basis"]) for c in holdings["coins"]] == [
        (linked, str(first), 400, "4.00"),
        (received, f"{event}@2", 600, "6.00"),
    ]
    assert {(r["lot"], r["sats"]) for r in holdings["rows"]} == {
        (str(first), 400),
        (f"{event}@1", 300),
        (f"{event}@2", 600),
    }


def test_an_allocation_that_would_split_identical_outputs_blocks_every_report_adr0052(world: World) -> None:
    """A coin from outside (700) draws a 2024 buy's 700 from the pool; a 2024 consolidation splits it into
    two identical outputs of 350. An allocation of two lots of 350 would give them different lots by
    their position alone (ADR 0041 §2.3, §3): every report blocks, naming both outputs."""
    tracing.set_tracking_start(world.db, world.wallet, datetime(2025, 6, 1, tzinfo=UTC), at=NOW)
    world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 700, usd="7.00")
    received = _received(world, "2024-03-01T12:00:00+00:00", 700)
    coin = TxIn(Outpoint(received, 0), 0xFFFFFFFD, TxOut(700, WALLET_SCRIPT, KEYHASH))
    outs = [TxOut(350, WALLET_SCRIPT, KEYHASH), TxOut(350, WALLET_SCRIPT, KEYHASH)]
    tx = world._tx("2024-04-01T12:00:00+00:00", [coin], outs)
    spent = chain_cache.Activity(
        "spend", WALLET_SCRIPT, tx.txid, 0, 700, tx.blockhash or "", 100 + int(tx.txid, 16), coin.prevout
    )
    chain_cache.put_activity(world.db, [spent], TIP)
    lots = [
        {"sats": 350, "basis": "3.00", "acquired": "2022-01-01"},
        {"sats": 350, "basis": "4.00", "acquired": "2023-01-01"},
    ]
    body = {"usd": "7.00", "method": "by the wallet's coins", "lots": lots}
    event = world.add("opening_allocation_2025", world.wallet, "2025-01-03T12:00:00Z", 700, **body)
    block = {
        "kind": "untraced",
        "event": event,
        "reason": "opening_identical_outputs",
        "outputs": [f"{tx.txid}:0", f"{tx.txid}:1"],
    }
    for route in ROUTES:
        reply = world.get(route)
        assert reply.status == 200, (route, reply.body)
        assert reply.json()["blocked"] == [block], route  # only this block
