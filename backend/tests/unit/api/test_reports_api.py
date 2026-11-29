"""The report routes (PLAN §8, M7; ADR 0011, ADR 0040, ADR 0044): Form 8949, income, the year summary,
holdings and the audit trail, each from one ledger run, through `services.reports.Reports`. Synthetic
data only."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from coinacct.api.app import create_app
from coinacct.api.session import Sessions
from coinacct.domain.version import APP_VERSION
from coinacct.services.events import Events
from coinacct.services.ledger import Ledger
from coinacct.services.reports import UNSUPPORTED, Reports
from coinacct.services.startup import NodeStatus
from coinacct.storage import accounts as ac
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.storage.settings import set_time_zone
from coinacct.tax.reports import NOT_RECORDED, POSITIONS
from coinacct.tax.rules import RULESET

from .asgi import PORT, Reply, call

TOKEN = "launch-token-for-tests"
NOW = "2026-10-14T12:00:00+00:00"
ROUTES = (
    "/api/reports/8949?year=2025",
    "/api/reports/income?year=2025",
    "/api/reports/summary?year=2025",
    "/api/reports/holdings?as_of=2025-12-31",
    "/api/reports/audit-trail?year=2025",
)
ENVELOPE = ("app_version", "ruleset", "settings", "input_hash", "input_hash_format", "unsupported")
FIFO_WARNING = (
    "your choice of lots for this event couldn't be applied, so it wasn't used: FIFO was used instead"
)


class World:
    def __init__(self, tmp_path: Path) -> None:
        d = tmp_path / "data"
        d.mkdir(mode=0o700)
        data = open_data_dir(str(d))
        self.db = open_db(data)
        record_chain(self.db, "regtest")
        self.wallet = ac.add_tax_account(self.db, "Wallet", "self_custody")
        exchange = ac.add_entity(self.db, "Some exchange", "exchange")
        self.exchange = ac.add_tax_account(
            self.db, "Exchange", "custodial", entity_id=exchange, issues_1099da=True
        )
        self.no_form = ac.add_tax_account(self.db, "No 1099-DA", "custodial", entity_id=exchange)
        reader = lambda: open_reader(data)  # noqa: E731 - one opener for both services
        self.app = create_app(
            port=PORT,
            sessions=Sessions(TOKEN),
            status=lambda: NodeStatus(online=False, chain="regtest", reasons=()),
            on_quit=lambda: None,
            events=Events(self.db, reader, now=lambda: NOW),
            reports=Reports(Ledger(reader)),
        )
        session = call(self.app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
        self.auth = {"Authorization": f"Bearer {session}"}

    def add(self, kind: str, account: int, at: str, sats: int, **kw: Any) -> int:
        body = {"kind": kind, "account": account, "at": at, "sats": sats, **kw}
        reply = call(self.app, "POST", "/api/events", headers=self.auth, json_body=body)
        assert reply.status == 201, reply.body
        event_id: int = reply.json()["id"]
        return event_id

    def identify(self, event_id: int, *choices: tuple[int | str, int]) -> None:
        body = {"id": event_id, "choices": [{"lot": str(lot), "sats": sats} for lot, sats in choices]}
        assert call(self.app, "POST", "/api/events/identify", headers=self.auth, json_body=body).status == 200

    def get(self, path: str) -> Reply:
        return call(self.app, "GET", path, headers=self.auth)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = World(tmp_path)
    yield w
    w.db.close()


def _sales(w: World) -> dict[str, int]:
    """A wallet spend, a sale on an exchange that issues a 1099-DA and a spend sent straight from an
    exchange that doesn't, each in 2025, with lots of both terms."""
    ids = {
        "wa": w.add("buy", w.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00"),
        "wb": w.add("buy", w.wallet, "2025-01-02T12:00:00Z", 1_000, usd="20.00"),
        "xa": w.add("buy", w.exchange, "2024-02-01T12:00:00Z", 1_000, usd="10.00"),
        "xb": w.add("buy", w.exchange, "2025-03-01T12:00:00Z", 1_000, usd="30.00"),
        "na": w.add("buy", w.no_form, "2025-01-05T12:00:00Z", 1_000, usd="10.00"),
        "nsale": w.add("spend", w.no_form, "2025-02-01T12:00:00Z", 1_000, usd="15.00"),
        "spend": w.add("spend", w.wallet, "2025-06-01T12:00:00Z", 1_500, usd="90.00"),
        "xsale": w.add("sell", w.exchange, "2025-07-01T12:00:00Z", 2_000, usd="100.00"),
    }
    return ids


def test_the_reports_need_a_session_t104(world: World) -> None:
    for route in ROUTES:
        assert call(world.app, "GET", route).status == 401


def test_form_8949_takes_each_disposals_box_from_its_account_t510(world: World) -> None:
    """2025: a wallet's spend is I/L; an exchange's sale H/K (ADR 0011); a spend sent straight from an
    exchange that issues no 1099-DA, I/L (ADR 0043)."""
    ids = _sales(world)
    reply = world.get("/api/reports/8949?year=2025")
    assert reply.status == 200
    out = reply.json()
    rows = [
        (r["box"], r["event"], r["lot"], r["proceeds"], r["basis"], r["gain"], r["long_term"])
        for r in out["rows"]
    ]
    assert rows == [
        ("H", ids["xsale"], str(ids["xb"]), "50.00", "30.00", "20.00", False),
        ("I", ids["nsale"], str(ids["na"]), "15.00", "10.00", "5.00", False),
        ("I", ids["spend"], str(ids["wb"]), "30.00", "10.00", "20.00", False),
        ("K", ids["xsale"], str(ids["xa"]), "50.00", "10.00", "40.00", True),
        ("L", ids["spend"], str(ids["wa"]), "60.00", "10.00", "50.00", True),
    ]
    first = out["rows"][0]
    assert (first["description"], first["acquired"], first["sold"], first["inherited"]) == (
        "0.00001000 BTC",
        "2025-03-01",
        "2025-07-01",
        False,
    )
    assert [(t["box"], t["rows"], t["proceeds"], t["basis"], t["gain"]) for t in out["totals"]] == [
        ("H", 1, "50.00", "30.00", "20.00"),
        ("I", 2, "45.00", "20.00", "25.00"),
        ("K", 1, "50.00", "10.00", "40.00"),
        ("L", 1, "60.00", "10.00", "50.00"),
    ]
    assert (out["tax_year"], out["ruleset"], out["positions"]) == (2025, RULESET, list(POSITIONS))
    assert (out["late"], out["replay_stopped"], out["stale"], out["automatic"]) == ([], None, [], [])
    assert world.get("/api/reports/8949?year=2024").json()["rows"] == []  # nothing was sold in 2024


def test_the_income_summary_and_the_year_summary(world: World) -> None:
    _sales(world)
    miner = ac.add_tax_account(world.db, "Mining wallet", "self_custody")
    pay = world.add("income", miner, "2025-04-01T12:00:00Z", 2_000, usd="25.00")
    world.add("income", miner, "2024-04-01T12:00:00Z", 1_000, usd="5.00")  # another year's
    income = world.get("/api/reports/income?year=2025").json()
    assert income["rows"] == [{"event": pay, "received": "2025-04-01", "sats": 2_000, "fmv": "25.00"}]
    assert (income["tax_year"], income["total"], income["ruleset"], income["stale"]) == (
        2025,
        "25.00",
        RULESET,
        [],
    )
    summary = world.get("/api/reports/summary?year=2025").json()
    assert (summary["short"], summary["long"]) == (
        {"rows": 3, "proceeds": "95.00", "basis": "50.00", "gain": "45.00"},
        {"rows": 2, "proceeds": "110.00", "basis": "20.00", "gain": "90.00"},
    )
    assert (summary["positions"], summary["late"], summary["replay_stopped"]) == (list(POSITIONS), [], None)


def test_holdings_are_the_lots_held_on_the_date(world: World) -> None:
    ids = _sales(world)
    out = world.get("/api/reports/holdings?as_of=2025-03-15").json()  # after the first sale only
    assert [(h["lot"], h["account"], h["sats"], h["basis"], h["long_term"]) for h in out["rows"]] == [
        (str(ids["wa"]), world.wallet, 1_000, "10.00", True),
        (str(ids["wb"]), world.wallet, 1_000, "20.00", False),
        (str(ids["xa"]), world.exchange, 1_000, "10.00", True),
        (str(ids["xb"]), world.exchange, 1_000, "30.00", False),
    ]
    assert (out["as_of"], out["rows"][0]["loss_basis"], out["rows"][0]["loss_from"]) == (
        "2025-03-15",
        None,
        None,
    )
    assert (out["ruleset"], out["late"], out["replay_stopped"], out["stale"]) == (RULESET, [], None, [])
    later = world.get("/api/reports/holdings?as_of=2026-01-03").json()
    assert [(h["lot"], h["sats"], h["basis"], h["long_term"]) for h in later["rows"]] == [
        (str(ids["wb"]), 500, "10.00", True)
    ]


def test_an_unknown_basis_blocks_every_report_t509(world: World) -> None:
    gift = world.add(
        "gift_in", world.wallet, "2024-01-02T12:00:00Z", 1_000, fmv="10.00", donor_acquired="2020-01-01"
    )
    for route in ROUTES:
        reply = world.get(route)
        assert reply.status == 200
        out = reply.json()
        envelope = {k: out.pop(k) for k in ENVELOPE}  # shown in full by the envelope's tests
        assert out == {
            "blocked": [{"kind": "unknown_basis", "lot": str(gift)}],
            "positions": list(POSITIONS),  # ADR 0040's among them (PLAN M7)
            "stale": [],
            "automatic": [],
        }
        assert envelope["unsupported"] == list(UNSUPPORTED)
        assert (envelope["ruleset"], envelope["input_hash_format"]) == (RULESET, 1)


def test_an_event_on_a_reorged_transaction_blocks_every_report_t506(world: World) -> None:
    txid = "ab" * 32
    world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    event = world.add("buy", world.wallet, "2024-02-02T12:00:00Z", 1_000, usd="10.00", txid=txid)
    assert "blocked" not in world.get(ROUTES[0]).json()
    world.db.execute("INSERT INTO review_queue (txid) VALUES (?)", (txid,))  # as a reorg leaves it
    world.db.execute("INSERT INTO review_queue (txid) VALUES (?)", ("cd" * 32,))  # no event's
    for route in ROUTES:
        assert world.get(route).json()["blocked"] == [{"kind": "reorged", "event": event}]


def _stale(w: World) -> int:
    """A deposit with no choice moves FIFO's oldest lot; the exchange sale chose the lot it would
    otherwise have moved, so its choice is stale and takes FIFO (as in the ledger's tests)."""
    exchange = ac.add_entity(w.db, "Another exchange", "exchange")
    x = ac.add_tax_account(w.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    w.add("buy", w.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    b = w.add("buy", w.wallet, "2024-02-02T12:00:00Z", 1_000, usd="20.00")
    deposit = w.add("deposit", w.wallet, "2024-03-02T12:00:00Z", 1_000, to=x)
    sale = w.add("sell", x, "2025-03-01T12:00:00Z", 500, usd="30.00")
    w.identify(sale, (f"{b}@{deposit}", 500))
    return sale


def test_every_report_shows_a_stale_choices_warning_and_the_method_used_t508(world: World) -> None:
    """#323: a report without the warning would be wrong (ADR 0044)."""
    sale = _stale(world)
    for route in ROUTES:
        out = world.get(route).json()
        assert "blocked" not in out, route
        assert out["stale"] == [
            {"event": sale, "method": "fifo", "standing_order": False, "warning": FIFO_WARNING}
        ], route


def test_a_blocked_report_still_shows_the_stale_warning_t508(world: World) -> None:
    sale = _stale(world)
    world.add("sell", world.exchange, "2025-04-01T12:00:00Z", 100, usd="1.00")  # no lots there
    for route in ROUTES:
        out = world.get(route).json()
        assert out["blocked"][0]["kind"] == "missing_lots", route
        assert [s["event"] for s in out["stale"]] == [sale], route


def test_a_stale_choice_names_the_accounts_fifo_standing_order_t508(world: World) -> None:
    x = ac.add_tax_account(
        world.db, "Ordered wallet", "self_custody", standing_method="fifo", automatic=False
    )
    world.add("buy", x, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    elsewhere = world.add("buy", world.wallet, "2024-01-03T12:00:00Z", 1_000, usd="10.00")
    spend = world.add("spend", x, "2025-03-01T12:00:00Z", 500, usd="30.00")
    world.identify(spend, (elsewhere, 500))  # another account's lot: stale from the start (#313)
    (stale,) = world.get("/api/reports/8949?year=2025").json()["stale"]
    assert stale == {
        "event": spend,
        "method": "fifo",
        "standing_order": True,
        "warning": "your choice of lots for this event couldn't be applied, so it wasn't used:"
        " the account's FIFO standing order was used instead",
    }


FULLWIDTH_2025 = "%EF%BC%92%EF%BC%90%EF%BC%92%EF%BC%95"  # digits, but not ASCII ones


@pytest.mark.parametrize("year", ["2012", "2027", "0000", "abcd", "+202", FULLWIDTH_2025, "20255", ""])
def test_a_year_without_a_rule_set_is_a_422(world: World, year: str) -> None:
    for kind in ("8949", "income", "summary", "audit-trail"):
        reply = world.get(f"/api/reports/{kind}?year={year}")
        assert (reply.status, reply.json()) == (
            422,
            {"error": "a tax year is a whole number from 2013 to 2026"},
        )


@pytest.mark.parametrize("as_of", ["2025-02-30", "2025-1-01", "20250101", "2025-01-01T00:00", ""])
def test_a_malformed_date_is_a_422(world: World, as_of: str) -> None:
    reply = world.get(f"/api/reports/holdings?as_of={as_of}")
    assert (reply.status, reply.json()) == (422, {"error": "as_of is a date, YYYY-MM-DD"})


def test_a_missing_or_overlong_parameter_is_a_422(world: World) -> None:
    for path in (
        "/api/reports/8949",
        "/api/reports/holdings",
        "/api/reports/audit-trail",
        "/api/reports/summary?year=" + "2" * 9,
    ):
        assert (world.get(path).status, world.get(path).json()) == (422, {"error": "invalid request"})


def test_the_audit_trail_lists_the_years_lot_movements_t503(world: World) -> None:
    """PLAN §8: each event with its lots, a fee carry (ADR 0043), the choice and its lateness (ADR 0008
    §4). A deposit of a's 1,000 sats and b's one sat pays a 1-sat fee: b's part is all fee, so its $1
    joins a's moved part, $11. The sale chose c late; FIFO would have sold half of a's moved part."""
    exchange = ac.add_entity(world.db, "Another exchange", "exchange")
    x = ac.add_tax_account(world.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    a = world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    b = world.add("buy", world.wallet, "2024-02-02T12:00:00Z", 1, usd="1.00")
    c = world.add("buy", x, "2025-01-05T12:00:00Z", 500, usd="40.00")
    deposit = world.add("deposit", world.wallet, "2025-02-01T12:00:00Z", 1_001, to=x, fee_sats=1)
    sale = world.add("sell", x, "2025-03-01T12:00:00Z", 500, usd="30.00")
    world.identify(sale, (c, 500))
    out = world.get("/api/reports/audit-trail?year=2025").json()
    assert (out["tax_year"], out["ruleset"], out["positions"], out["not_recorded"]) == (
        2025,
        RULESET,
        list(POSITIONS),
        list(NOT_RECORDED),
    )
    assert [(m["event"], m["kind"], m["method"]) for m in out["movements"]] == [
        (c, "buy", None),
        (deposit, "deposit", "fifo"),
        (sale, "sell", "specific_identification"),
    ]
    buy, moved, sold = out["movements"]
    assert buy == {
        "kind": "buy",
        "event": c,
        "account": x,
        "on": "2025-01-05",
        "sats": 500,
        "basis": "40.00",
        "fmv": None,
        "donor_acquired": None,
        "donor_always_long": False,
        "allocations": [],
        "gifts": [],
        "moves": [],
        "created": [],
        "method": None,
        "late": None,
        "stale": False,
        "dropped_picks": None,
        "dropped_at": None,
        "ignored_by_automatic": False,
        "standing_order": False,
        "txid": None,
    }
    assert (moved["to"], moved["fee_sats"], moved["picks"], moved["missing_basis"]) == (x, 1, None, None)
    assert [
        (p["lot"], p["into"], p["sats"], p["basis"], p["carried_fee"], p["carried_from"])
        for p in moved["moves"]
    ] == [(str(a), f"{a}@{deposit}", 1_000, "11.00", 1, [str(b)])]
    assert (sold["picks"], sold["identified_at"], sold["proceeds"], sold["stale"]) == (
        [{"lot": str(c), "sats": 500}],
        NOW,
        "30.00",
        False,
    )
    assert [(p["lot"], p["sats"], p["basis"], p["proceeds"]) for p in sold["allocations"]] == [
        (str(c), 500, "40.00", "30.00")
    ]
    assert sold["late"]["event"] == sale and sold["late"]["replayed"] is True
    assert [(p["lot"], p["basis"]) for p in sold["late"]["standing"]] == [(f"{a}@{deposit}", "5.50")]
    assert out["late"] == [sold["late"]]
    assert (out["replay_stopped"], out["stale"]) == (None, [])
    assert [m["event"] for m in world.get("/api/reports/audit-trail?year=2024").json()["movements"]] == [a, b]


def test_the_audit_trail_marks_a_stale_choice_as_taking_fifo_adr0044(world: World) -> None:
    sale = _stale(world)
    out = world.get("/api/reports/audit-trail?year=2025").json()
    (sold,) = out["movements"]
    assert (sold["event"], sold["method"], sold["stale"], sold["picks"]) == (sale, "fifo", True, None)
    assert [s["event"] for s in out["stale"]] == [sale]


def test_the_audit_trail_shows_a_withdrawals_created_lot_adr0009(world: World) -> None:
    withdrawal = world.add(
        "withdrawal",
        world.no_form,
        "2025-02-01T12:00:00Z",
        300,
        to=world.wallet,
        missing_basis="3.00",
        missing_acquired="2023-01-01",
    )
    (moved,) = world.get("/api/reports/audit-trail?year=2025").json()["movements"]
    lot = f"{withdrawal}@@unrecorded"
    assert (moved["missing_basis"], moved["missing_acquired"]) == ("3.00", "2023-01-01")
    assert [
        (c["lot"], c["account"], c["sats"], c["basis"], c["unknown_basis"]) for c in moved["created"]
    ] == [(lot, world.no_form, 300, "3.00", False)]
    assert [(p["lot"], p["into"], p["to"]) for p in moved["moves"]] == [
        (lot, f"{lot}@{withdrawal}", world.wallet)
    ]


def test_the_audit_trail_shows_a_stale_entrys_dropped_choice_adr0044(world: World) -> None:
    """#385: the deposit moved a's 1,000 sats, which the sale's choice named as b's moved part: stale,
    so FIFO sold half of a's, and the entry shows the lots and sats chosen, and when."""
    exchange = ac.add_entity(world.db, "Another exchange", "exchange")
    x = ac.add_tax_account(world.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    a = world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    b = world.add("buy", world.wallet, "2024-02-02T12:00:00Z", 1_000, usd="20.00")
    deposit = world.add("deposit", world.wallet, "2024-03-02T12:00:00Z", 1_000, to=x)
    sale = world.add("sell", x, "2025-03-01T12:00:00Z", 500, usd="30.00")
    world.identify(sale, (f"{b}@{deposit}", 500))
    (sold,) = world.get("/api/reports/audit-trail?year=2025").json()["movements"]
    assert (sold["event"], sold["stale"], sold["picks"], sold["ignored_by_automatic"]) == (
        sale,
        True,
        None,
        False,
    )
    assert (sold["dropped_picks"], sold["dropped_at"]) == ([{"lot": f"{b}@{deposit}", "sats": 500}], NOW)
    assert [(p["lot"], p["sats"], p["basis"]) for p in sold["allocations"]] == [
        (f"{a}@{deposit}", 500, "5.00")
    ]


def test_the_audit_trail_marks_a_choice_automatic_mode_didnt_use_adr0021(world: World) -> None:
    """#385: the wallet is in automatic mode over no standing order, so its spend's stored choice of b
    is set aside and FIFO spends a; the entry says so, and shows no dropped choice (it isn't stale)."""
    a = world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    b = world.add("buy", world.wallet, "2024-02-02T12:00:00Z", 1_000, usd="20.00")
    spend = world.add("spend", world.wallet, "2025-03-01T12:00:00Z", 500, usd="30.00")
    world.identify(spend, (b, 500))
    out = world.get("/api/reports/audit-trail?year=2025").json()
    (spent,) = out["movements"]
    assert (spent["event"], spent["method"], spent["ignored_by_automatic"], spent["stale"]) == (
        spend,
        "fifo",
        True,
        False,
    )
    assert (spent["picks"], spent["dropped_picks"], spent["standing_order"]) == (None, None, False)
    assert [p["lot"] for p in spent["allocations"]] == [str(a)]
    assert out["automatic"] == [spend]


def test_the_audit_trail_tells_a_fifo_standing_order_from_the_fallback_t508(world: World) -> None:
    """#385: the ordered wallet's spend took its FIFO standing order; the default wallet's, FIFO."""
    ordered = ac.add_tax_account(world.db, "Ordered wallet", "self_custody", standing_method="fifo")
    world.add("buy", ordered, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    world.add("buy", world.wallet, "2024-01-03T12:00:00Z", 1_000, usd="10.00")
    by_order = world.add("spend", ordered, "2025-03-01T12:00:00Z", 500, usd="30.00")
    by_default = world.add("spend", world.wallet, "2025-03-02T12:00:00Z", 500, usd="30.00")
    out = world.get("/api/reports/audit-trail?year=2025").json()
    assert [(m["event"], m["method"], m["standing_order"]) for m in out["movements"]] == [
        (by_order, "fifo", True),
        (by_default, "fifo", False),
    ]


def test_the_audit_trail_shows_an_inherited_donor_lot_241(world: World) -> None:
    """#385: a gift whose donor inherited the coins is always long-term (IRC §1223(9))."""
    gift = world.add(
        "gift_in",
        world.wallet,
        "2025-02-01T12:00:00Z",
        1_000,
        usd="4.00",
        fmv="10.00",
        donor_acquired="2024-12-01",
        donor_always_long=True,
    )
    plain = world.add(
        "gift_in",
        world.wallet,
        "2025-02-02T12:00:00Z",
        1_000,
        usd="4.00",
        fmv="8.00",
        donor_acquired="2024-12-01",
    )
    out = world.get("/api/reports/audit-trail?year=2025").json()
    assert [
        (m["event"], m["kind"], m["basis"], m["fmv"], m["donor_acquired"], m["donor_always_long"])
        for m in out["movements"]
    ] == [
        (gift, "gift_in", "4.00", "10.00", "2024-12-01", True),
        (plain, "gift_in", "4.00", "8.00", "2024-12-01", False),
    ]


def test_the_audit_trail_shows_each_stored_events_txid_t503(world: World) -> None:
    """#386: the stored txid of a buy and of a deposit, and none for an event stored without one."""
    exchange = ac.add_entity(world.db, "Another exchange", "exchange")
    x = ac.add_tax_account(world.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    bought = world.add("buy", world.wallet, "2025-01-02T12:00:00Z", 1_000, usd="10.00", txid="ab" * 32)
    deposit = world.add("deposit", world.wallet, "2025-02-01T12:00:00Z", 1_000, to=x, txid="cd" * 32)
    sale = world.add("sell", x, "2025-03-01T12:00:00Z", 500, usd="30.00")
    out = world.get("/api/reports/audit-trail?year=2025").json()
    assert [(m["event"], m["txid"]) for m in out["movements"]] == [
        (bought, "ab" * 32),
        (deposit, "cd" * 32),
        (sale, None),
    ]
    assert not any("txid" in line for line in out["not_recorded"])


def _settings(w: World, time_zone: str = "UTC") -> dict[str, Any]:
    def account(i: int, kind: str, issues_1099da: bool) -> dict[str, Any]:
        return {
            "id": i,
            "kind": kind,
            "standing_method": None,
            "automatic": True,
            "issues_1099da": issues_1099da,
        }

    return {
        "time_zone": time_zone,
        "accounts": [
            account(w.wallet, "self_custody", False),
            account(w.exchange, "custodial", True),
            account(w.no_form, "custodial", False),
        ],
    }


def _hash(out: dict[str, Any]) -> str:
    digest = out["input_hash"]
    assert isinstance(digest, str) and len(digest) == 64 and set(digest) <= set("0123456789abcdef")
    return digest


def test_every_report_carries_the_envelope_t507(world: World) -> None:
    """#358: the app version, the tax-affecting settings, the input hash and the unsupported list, on
    every route; the same input gives every route the same hash."""
    _sales(world)
    set_time_zone(world.db, "America/New_York")
    hashes = set()
    for route in ROUTES:
        out = world.get(route).json()
        assert "blocked" not in out, route
        assert out["app_version"] == APP_VERSION, route
        assert (out["ruleset"], out["input_hash_format"]) == (RULESET, 1), route
        assert out["settings"] == _settings(world, "America/New_York"), route
        assert out["unsupported"] == list(UNSUPPORTED), route
        hashes.add(_hash(out))
    assert len(hashes) == 1
    assert world.get(ROUTES[0]).json()["input_hash"] in hashes  # stable across requests


def test_a_blocked_report_carries_the_envelope_t507(world: World) -> None:
    world.add(
        "gift_in", world.wallet, "2024-01-02T12:00:00Z", 1_000, fmv="10.00", donor_acquired="2020-01-01"
    )
    for route in ROUTES:
        out = world.get(route).json()
        assert out["blocked"][0]["kind"] == "unknown_basis", route
        assert (
            out["app_version"],
            out["ruleset"],
            out["settings"],
            out["input_hash_format"],
            out["unsupported"],
        ) == (APP_VERSION, RULESET, _settings(world), 1, list(UNSUPPORTED)), route
        assert type(out["input_hash_format"]) is int, route
        _hash(out)


def test_a_blocked_report_states_the_same_positions_as_a_built_one_adr0040(world: World) -> None:
    """PLAN M7: every report prints ADR 0040's position, a blocked one too; it has no figures, so no
    late warnings or stopped replay."""
    world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    built = {route: world.get(route).json()["positions"] for route in ROUTES}
    world.add("sell", world.exchange, "2025-04-01T12:00:00Z", 100, usd="1.00")  # no lots there
    for route in ROUTES:
        out = world.get(route).json()
        assert out["blocked"][0]["kind"] == "missing_lots", route
        assert out["positions"] == built[route] == list(POSITIONS), route
        assert any(p.startswith("ADR 0040:") for p in out["positions"]), route
        assert "late" not in out and "replay_stopped" not in out, route


def test_the_input_hash_follows_the_input_t503(world: World) -> None:
    """The hash changes with an event, the time zone and an account's setting, and comes back when
    the input does."""
    _sales(world)
    first = _hash(world.get(ROUTES[2]).json())
    set_time_zone(world.db, "Pacific/Auckland")
    zoned = _hash(world.get(ROUTES[2]).json())
    set_time_zone(world.db, "UTC")
    assert _hash(world.get(ROUTES[2]).json()) == first != zoned
    world.db.execute("UPDATE tax_account SET automatic = 0 WHERE id = ?", (world.no_form,))
    unautomatic = _hash(world.get(ROUTES[2]).json())
    assert unautomatic != first
    world.add("buy", world.wallet, "2025-08-01T12:00:00Z", 1, usd="0.01")
    assert _hash(world.get(ROUTES[2]).json()) not in (first, zoned, unautomatic)


def test_a_stale_audit_trail_entry_names_the_standing_order_its_warning_does_391(world: World) -> None:
    """#391: the entry of a stale choice in an account with a FIFO standing order says FIFO was that
    order, as the report's stale warning does."""
    x = ac.add_tax_account(
        world.db, "Ordered wallet", "self_custody", standing_method="fifo", automatic=False
    )
    world.add("buy", x, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    elsewhere = world.add("buy", world.wallet, "2024-01-03T12:00:00Z", 1_000, usd="10.00")
    spend = world.add("spend", x, "2025-03-01T12:00:00Z", 500, usd="30.00")
    world.identify(spend, (elsewhere, 500))  # another account's lot: stale from the start (#313)
    out = world.get("/api/reports/audit-trail?year=2025").json()
    (stale,) = out["stale"]
    (entry,) = [m for m in out["movements"] if m["event"] == spend]
    assert (entry["stale"], entry["method"]) == (True, "fifo")
    assert entry["standing_order"] == stale["standing_order"] is True
    assert {
        "id": x,
        "kind": "self_custody",
        "standing_method": "fifo",
        "automatic": False,
        "issues_1099da": False,
    } in out["settings"]["accounts"]
