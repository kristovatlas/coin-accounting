"""The report routes (PLAN §8, M7; ADR 0011, ADR 0040, ADR 0044): Form 8949, income, the year summary,
holdings and the audit trail, each from one ledger run, through `services.reports.Reports`. Synthetic
data only."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from coinacct.api.app import create_app
from coinacct.api.session import Sessions
from coinacct.domain.chain import Outpoint, Tx, TxIn, TxOut
from coinacct.domain.version import APP_VERSION
from coinacct.services import ledger as ledger_service
from coinacct.services.events import Events
from coinacct.services.ledger import Ledger
from coinacct.services.reports import UNSUPPORTED, Reports
from coinacct.services.startup import NodeStatus
from coinacct.storage import accounts as ac
from coinacct.storage import block_times, chain_cache, tracing
from coinacct.storage.chain_state import Tip, record_chain, set_tip
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.storage.settings import set_confirmations, set_time_zone
from coinacct.tax.reports import NOT_RECORDED, POSITIONS
from coinacct.tax.rules import RULESET
from tests.unit.services.test_ledger import cover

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
ENVELOPE = (
    "app_version",
    "ruleset",
    "settings",
    "input_hash",
    "input_hash_format",
    "unsupported",
    "suggested",
)
# synthetic scripts: the wallet's own, someone else's, and an exchange's deposit address
WALLET_SCRIPT, STRANGER, EXCHANGE_SCRIPT = ("0014" + byte * 20 for byte in ("11", "33", "44"))
KEYHASH = "witness_v0_keyhash"
TIP = Tip(f"{900:064x}", 900)  # every cached transaction is well past the confirmation threshold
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
        self.track(self.wallet)
        ac.add_addresses(
            self.db, [(WALLET_SCRIPT, None)], entity_id=1, tax_account_id=self.wallet, source="manual"
        )
        set_tip(self.db, TIP)
        cover(self.db)
        self._txs = 0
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
            reports=Reports(Ledger(reader), now=lambda: datetime.fromisoformat(NOW)),  # a fixed clock
        )
        session = call(self.app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
        self.auth = {"Authorization": f"Bearer {session}"}

    def add(self, kind: str, account: int, at: str, sats: int, **kw: Any) -> int:
        body = {"kind": kind, "account": account, "at": at, "sats": sats, **kw}
        reply = call(self.app, "POST", "/api/events", headers=self.auth, json_body=body)
        assert reply.status == 201, reply.body
        event_id: int = reply.json()["id"]
        return event_id

    def track(self, wallet: int) -> None:
        """Track a self-custody account from 2020: its spends are coin-traced (ADR 0041)."""
        tracing.set_tracking_start(self.db, wallet, datetime(2020, 1, 1, tzinfo=UTC), at=NOW)

    def _tx(self, at: str, ins: list[TxIn], outs: list[TxOut]) -> Tx:
        """Cache a transaction confirmed at `at`, each in a later block than the last."""
        self._txs += 1
        n = self._txs
        when = int(datetime.fromisoformat(at).timestamp())
        tx = Tx(f"{n:064x}", f"{100 + n:064x}", 800 - n, when, tuple(ins), tuple(outs))
        chain_cache.put_tx(self.db, tx, 100 + n, TIP)
        chain_cache.put_position(self.db, tx.txid, tx.blockhash or "", 1, TIP)  # as a sync records it
        return tx

    def coin(self, event_id: int, at: str, sats: int) -> TxIn:
        """A coin of the wallet's from outside, at the arrival's own time, linked to its lots."""
        source = TxIn(Outpoint(f"{999:064x}", self._txs), 0xFFFFFFFD, TxOut(sats, STRANGER, KEYHASH))
        tx = self._tx(at, [source], [TxOut(sats, WALLET_SCRIPT, KEYHASH)])
        tracing.add_link(self.db, event_id, tracing.Link(tx.txid, 0, sats), at=NOW)
        return TxIn(Outpoint(tx.txid, 0), 0xFFFFFFFD, TxOut(sats, WALLET_SCRIPT, KEYHASH))

    def buy(self, at: str, sats: int, usd: str) -> tuple[int, TxIn]:
        """A buy withdrawn to the wallet as one coin: the event and the coin."""
        event = self.add("buy", self.wallet, at, sats, usd=usd)
        return event, self.coin(event, at, sats)

    def spend_tx(self, at: str, coins: list[TxIn], paid: int, to: str = STRANGER, fee: int = 0) -> str:
        """A wallet transaction spending `coins`, paying `paid` sats to `to` and `fee` to the miner, the
        rest back as change: its txid."""
        change = sum(c.spent.sats for c in coins if c.spent is not None) - paid - fee
        outs = [TxOut(paid, to, KEYHASH)] + ([TxOut(change, WALLET_SCRIPT, KEYHASH)] if change else [])
        return self._tx(at, coins, outs).txid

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
    wa, coin_a = w.buy("2024-01-02T12:00:00+00:00", 1_000, "10.00")
    wb, coin_b = w.buy("2025-01-02T12:00:00+00:00", 1_000, "20.00")
    spent = w.spend_tx("2025-06-01T12:00:00+00:00", [coin_a, coin_b], 1_500)
    ids = {
        "wa": wa,
        "wb": wb,
        "xa": w.add("buy", w.exchange, "2024-02-01T12:00:00Z", 1_000, usd="10.00"),
        "xb": w.add("buy", w.exchange, "2025-03-01T12:00:00Z", 1_000, usd="30.00"),
        "na": w.add("buy", w.no_form, "2025-01-05T12:00:00Z", 1_000, usd="10.00"),
        "nsale": w.add("spend", w.no_form, "2025-02-01T12:00:00Z", 1_000, usd="15.00"),
        "spend": w.add("spend", w.wallet, "2025-06-01T12:00:00Z", 1_500, usd="90.00", txid=spent),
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
    world.track(miner)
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

    # the coin-traced wallet's coins, each with its lot's share of the basis and the holding period on
    # the date: what a sale of that coin would take, for the sell planner (ADR 0041)
    def coin(n: int, vout: int) -> str:  # an output of the world's nth cached transaction
        return f"{n:064x}:{vout}"

    picked = ("outpoint", "lot", "sats", "basis", "loss_basis", "acquired", "long_term", "loss_long_term")
    assert [tuple(c[k] for k in picked) for c in out["coins"]] == [
        (coin(1, 0), str(ids["wa"]), 1_000, "10.00", None, "2024-01-02", True, None),
        (coin(2, 0), str(ids["wb"]), 1_000, "20.00", None, "2025-01-02", False, None),
    ]
    assert [set(c) for c in out["coins"]] == [set(picked)] * 2
    # after the spend: the change holds half of the later lot, now long-term
    assert [tuple(c[k] for k in picked) for c in later["coins"]] == [
        (coin(3, 1), str(ids["wb"]), 500, "10.00", None, "2025-01-02", True, None)
    ]


def test_holdings_today_are_on_the_date_the_server_takes_in_the_tax_time_zone(world: World) -> None:
    """`as_of=today`: the server picks the date (the sell planner's), in the zone tax dates are taken in,
    and names it; any other word is refused like a malformed date."""
    _sales(world)
    out = world.get("/api/reports/holdings?as_of=today").json()
    # the fixture's clock, 2026-10-14T12:00Z, in the zone tax dates are taken in (the service test
    # covers one where the date differs from UTC's)
    assert (out["as_of"], out["settings"]["time_zone"]) == ("2026-10-14", "UTC")
    assert "blocked" not in out, out
    # the coins come from the run up to that date: the change holds half of the later lot, long-term
    assert [(c["outpoint"], c["sats"], c["basis"], c["long_term"]) for c in out["coins"]] == [
        (f"{3:064x}:1", 500, "10.00", True)
    ]
    reply = world.get("/api/reports/holdings?as_of=tomorrow")
    assert (reply.status, reply.json()) == (422, {"error": "as_of is a date, YYYY-MM-DD"})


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
            "after_the_fact": [],
        }
        assert envelope["unsupported"] == list(UNSUPPORTED)
        assert (envelope["ruleset"], envelope["input_hash_format"]) == (RULESET, 11)


def test_an_event_on_a_reorged_transaction_blocks_every_report_t506(world: World) -> None:
    txid = "ab" * 32
    world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    event = world.add("buy", world.wallet, "2024-02-02T12:00:00Z", 1_000, usd="10.00", txid=txid)
    assert "blocked" not in world.get(ROUTES[0]).json()
    world.db.execute("INSERT INTO review_queue (txid) VALUES (?)", (txid,))  # as a reorg leaves it
    world.db.execute("INSERT INTO review_queue (txid) VALUES (?)", ("ef" * 32,))  # a graph-only one's
    # no event's, but a wallet's activity named it (m0019)
    world.db.execute("INSERT INTO review_queue (txid, wallet) VALUES (?, 1)", ("cd" * 32,))
    for route in ROUTES:
        assert world.get(route).json()["blocked"] == [
            {"kind": "reorged", "event": event},
            # a received coin's or a link's: what was built on it can't be told any more (ADR 0041 §5)
            {"kind": "reorged", "txid": "cd" * 32},
        ]


def test_a_wallet_spend_below_the_confirmation_threshold_blocks_every_report_t207(world: World) -> None:
    """The ledger's own chain checks block a report too (ADR 0041 §5): with the tip just past the
    wallet's transactions, each has fewer confirmations than the default threshold."""
    ids = _sales(world)
    set_tip(world.db, Tip(f"{950:064x}", 104))  # the spend's block is 103: two confirmations
    for route in ROUTES:
        blocked = world.get(route).json()["blocked"]
        assert {"kind": "untraced", "event": ids["spend"], "reason": "unconfirmed"} in blocked, route


def test_a_wallet_transactions_block_names_its_stored_event_on_every_report_adr0041(world: World) -> None:
    """A wallet spend of a coin no arrival links: the engine blocks its wallet transaction (`uncovered`,
    ADR 0041 §3), and every report names the stored spend, never the engine's id for the transaction."""
    source = TxIn(Outpoint(f"{998:064x}", 0), 0xFFFFFFFD, TxOut(1_000, STRANGER, KEYHASH))
    funding = world._tx("2025-01-02T12:00:00+00:00", [source], [TxOut(1_000, WALLET_SCRIPT, KEYHASH)])
    coin = TxIn(Outpoint(funding.txid, 0), 0xFFFFFFFD, TxOut(1_000, WALLET_SCRIPT, KEYHASH))
    world.add("buy", world.wallet, "2025-01-02T12:00:00Z", 1_000, usd="10.00")  # linked to no coin
    sent = world.spend_tx("2025-03-01T12:00:00+00:00", [coin], 1_000)
    spend = world.add("spend", world.wallet, "2025-03-01T12:00:00Z", 1_000, usd="20.00", txid=sent)
    for route in ROUTES:
        reply = world.get(route)
        assert reply.status == 200, route
        blocked = reply.json()["blocked"]
        assert {"kind": "untraced", "event": spend, "reason": "uncovered"} in blocked, (route, blocked)


def _stale(w: World) -> int:
    """A deposit with no choice moves FIFO's oldest lot; the exchange sale chose the lot it would
    otherwise have moved, so its choice is stale and takes FIFO (as in the ledger's tests)."""
    exchange = ac.add_entity(w.db, "Another exchange", "exchange")
    x = ac.add_tax_account(w.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    _, coin_a = w.buy("2024-01-02T12:00:00+00:00", 1_000, "10.00")
    b, _ = w.buy("2024-02-02T12:00:00+00:00", 1_000, "20.00")
    sent = w.spend_tx("2024-03-02T12:00:00+00:00", [coin_a], 1_000, to=EXCHANGE_SCRIPT)
    deposit = w.add("deposit", w.wallet, "2024-03-02T12:00:00Z", 1_000, to=x, txid=sent)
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


@pytest.mark.parametrize("as_of", ["2025-02-30", "2025-1-01", "20250101", "2025-01-01T00:00", "", "Today"])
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
    §4). A wallet's deposit spends a's coin of 1,000 sats and b's of one sat, pays the exchange 1,000
    and a 1-sat fee: the coins choose the lots (ADR 0041 §2), b's part is all fee, so its $1 joins a's
    moved part, $11. The sale chose c late; FIFO would have sold half of a's moved part."""
    exchange = ac.add_entity(world.db, "Another exchange", "exchange")
    x = ac.add_tax_account(world.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    a, coin_a = world.buy("2024-01-02T12:00:00+00:00", 1_000, "10.00")
    b, coin_b = world.buy("2024-02-02T12:00:00+00:00", 1, "1.00")
    c = world.add("buy", x, "2025-01-05T12:00:00Z", 500, usd="40.00")
    sent = world.spend_tx("2025-02-01T12:00:00+00:00", [coin_a, coin_b], 1_000, to=EXCHANGE_SCRIPT, fee=1)
    deposit = world.add("deposit", world.wallet, "2025-02-01T12:00:00Z", 1_001, to=x, fee_sats=1, txid=sent)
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
        (deposit, "wallet_tx", "coins"),  # shown as its leaving event, with the transaction's txid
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
        "replaced": [],
        "draws": [],
        "fees": [],
        "method": None,
        "late": None,
        "stale": False,
        "dropped_picks": None,
        "dropped_at": None,
        "ignored_by_automatic": False,
        "standing_order": False,
        "txid": None,
        "block_time": None,  # an off-chain event has no block
        "block_time_override": None,
    }
    assert (moved["block_time"], moved["block_time_override"]) == ("2025-02-01T12:00:00+00:00", None)
    assert (
        moved["to"],
        moved["fee_sats"],
        moved["picks"],
        moved["missing_basis"],
        moved["txid"],
        moved["leaving_kind"],
    ) == (x, 1, None, None, sent, "deposit")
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


def test_the_audit_trail_shows_an_override_beside_its_block_time_adr0046(world: World) -> None:
    """ADR 0046 §6: the user's override sets the tax date, and the trail shows the block time beside it,
    so a stated date is never taken for the chain's (the CSV: `unit/services/test_exports.py`)."""
    _, coin = world.buy("2025-01-02T12:00:00+00:00", 1_000, "10.00")
    sent = world.spend_tx("2025-02-01T12:00:00+00:00", [coin], 1_000)
    world.add("spend", world.wallet, "2025-02-01T12:00:00Z", 1_000, usd="9.00", txid=sent)
    override = datetime(2025, 2, 1, 10, 30, tzinfo=UTC)
    block_times.set_block_time(world.db, sent, override, made_at=NOW)
    out = world.get("/api/reports/audit-trail?year=2025").json()
    [moved] = [m for m in out["movements"] if m["kind"] == "wallet_tx"]
    assert (moved["on"], moved["block_time"], moved["block_time_override"]) == (
        "2025-02-01",
        "2025-02-01T12:00:00+00:00",
        "2025-02-01T10:30:00+00:00",
    )


@pytest.mark.parametrize(("kind", "usd"), [("sell", "9.00"), ("spend", "9.00"), ("gift_out", "0.00")])
def test_the_audit_trail_names_a_wallet_transactions_leaving_kind_adr0041(
    world: World, kind: str, usd: str
) -> None:
    """A sale, a spend and a gift sent from a wallet are each a wallet transaction: its leaving
    event's kind tells them apart (T-503)."""
    _, coin = world.buy("2025-01-02T12:00:00+00:00", 1_000, "10.00")
    sent = world.spend_tx("2025-02-01T12:00:00+00:00", [coin], 1_000)
    leaving = world.add(kind, world.wallet, "2025-02-01T12:00:00Z", 1_000, usd=usd, txid=sent)
    out = world.get("/api/reports/audit-trail?year=2025").json()
    assert "blocked" not in out, out
    (moved,) = [m for m in out["movements"] if m["event"] == leaving]
    assert (moved["kind"], moved["leaving_kind"], moved["txid"]) == ("wallet_tx", kind, sent)


def test_the_audit_trail_lists_a_wallets_lots_on_no_coin_adr0041(world: World) -> None:
    """A wallet buy linked to no coin stays in the wallet's pool: the audit trail lists it, probably a
    duplicate buy or an unrecorded sale (ADR 0041 §4)."""
    unlinked = world.add("buy", world.wallet, "2025-01-02T12:00:00Z", 700, usd="7.00")
    out = world.get("/api/reports/audit-trail?year=2025").json()
    assert out["pool"] == [{"account": world.wallet, "lot": str(unlinked), "sats": 700}]
    assert [m["event"] for m in out["movements"]] == [unlinked]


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
    """#385: on an exchange (a custodial account's lots follow its choices; a wallet's follow its
    coins, ADR 0041), an earlier sale with no choice sold all of a by FIFO, so the later sale's choice
    of a is stale: FIFO sold half of b, and the entry shows the lots and sats chosen, and when."""
    exchange = ac.add_entity(world.db, "Another exchange", "exchange")
    x = ac.add_tax_account(world.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    a = world.add("buy", x, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    b = world.add("buy", x, "2024-02-02T12:00:00Z", 1_000, usd="20.00")
    world.add("sell", x, "2024-03-02T12:00:00Z", 1_000, usd="15.00")
    sale = world.add("sell", x, "2025-03-01T12:00:00Z", 500, usd="30.00")
    world.identify(sale, (a, 500))
    (sold,) = world.get("/api/reports/audit-trail?year=2025").json()["movements"]
    assert (sold["event"], sold["stale"], sold["picks"], sold["ignored_by_automatic"]) == (
        sale,
        True,
        None,
        False,
    )
    assert (sold["dropped_picks"], sold["dropped_at"]) == ([{"lot": str(a), "sats": 500}], NOW)
    assert [(p["lot"], p["sats"], p["basis"]) for p in sold["allocations"]] == [(str(b), 500, "10.00")]


def test_the_audit_trail_marks_a_choice_automatic_mode_didnt_use_adr0021(world: World) -> None:
    """#385: the exchange account is in automatic mode over no standing order, so its spend's stored
    choice of b is set aside and FIFO spends a; the entry says so, and shows no dropped choice (it isn't
    stale)."""
    a = world.add("buy", world.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    b = world.add("buy", world.exchange, "2024-02-02T12:00:00Z", 1_000, usd="20.00")
    spend = world.add("spend", world.exchange, "2025-03-01T12:00:00Z", 500, usd="30.00")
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
    """#385: the ordered exchange account's spend took its FIFO standing order; the default one's, FIFO
    (a wallet's coins choose its lots, ADR 0041)."""
    exchange = ac.add_entity(world.db, "Another exchange", "exchange")
    ordered = ac.add_tax_account(
        world.db, "Ordered exchange", "custodial", entity_id=exchange, standing_method="fifo"
    )
    world.add("buy", ordered, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    world.add("buy", world.no_form, "2024-01-03T12:00:00Z", 1_000, usd="10.00")
    by_order = world.add("spend", ordered, "2025-03-01T12:00:00Z", 500, usd="30.00")
    by_default = world.add("spend", world.no_form, "2025-03-02T12:00:00Z", 500, usd="30.00")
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
    """#386: the stored txid of a buy and of a withdrawal, and none for an event stored without one (a
    wallet spend's is its transaction's: `test_the_audit_trail_lists_the_years_lot_movements_t503`)."""
    exchange = ac.add_entity(world.db, "Another exchange", "exchange")
    x = ac.add_tax_account(world.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    world.add("buy", x, "2024-01-02T12:00:00Z", 2_000, usd="20.00")
    bought = world.add("buy", world.wallet, "2025-01-02T12:00:00Z", 1_000, usd="10.00", txid="ab" * 32)
    out_of_x = world.add("withdrawal", x, "2025-02-01T12:00:00Z", 1_000, to=world.wallet, txid="cd" * 32)
    sale = world.add("sell", x, "2025-03-01T12:00:00Z", 500, usd="30.00")
    out = world.get("/api/reports/audit-trail?year=2025").json()
    assert [(m["event"], m["txid"]) for m in out["movements"]] == [
        (bought, "ab" * 32),
        (out_of_x, "cd" * 32),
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
        "confirmations": 6,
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
        assert (out["ruleset"], out["input_hash_format"]) == (RULESET, 11), route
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
        ) == (APP_VERSION, RULESET, _settings(world), 11, list(UNSUPPORTED)), route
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
    """The hash changes with an event, the time zone, the confirmation threshold and an account's
    setting, and comes back when the input does."""
    _sales(world)
    first = _hash(world.get(ROUTES[2]).json())
    set_confirmations(world.db, 1)
    out = world.get(ROUTES[2]).json()
    assert (out["settings"]["confirmations"], _hash(out) != first) == (1, True)
    set_confirmations(world.db, 6)
    assert _hash(world.get(ROUTES[2]).json()) == first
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
    order, as the report's stale warning does (an exchange account: a wallet's coins choose its lots,
    ADR 0041)."""
    exchange = ac.add_entity(world.db, "Another exchange", "exchange")
    x = ac.add_tax_account(
        world.db, "Ordered exchange", "custodial", entity_id=exchange, standing_method="fifo", automatic=False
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
        "kind": "custodial",
        "standing_method": "fifo",
        "automatic": False,
        "issues_1099da": False,
    } in out["settings"]["accounts"]


def test_the_audit_trail_shows_a_received_coins_pool_draws_adr0041(world: World) -> None:
    """A coin from outside, before the wallet's tracking start, draws the pool's lot: the trail names it
    by its outpoint (it is no stored event) and lists its draws (T-503)."""
    tracing.set_tracking_start(world.db, world.wallet, datetime(2025, 6, 1, tzinfo=UTC), at=NOW)
    pooled = world.add("buy", world.wallet, "2025-01-02T12:00:00Z", 700, usd="7.00")
    source = TxIn(Outpoint(f"{998:064x}", 0), 0xFFFFFFFD, TxOut(5_000, STRANGER, KEYHASH))
    tx = world._tx("2025-02-01T12:00:00+00:00", [source], [TxOut(700, WALLET_SCRIPT, KEYHASH)])
    row = chain_cache.Activity("receive", WALLET_SCRIPT, tx.txid, 0, 700, tx.blockhash or "", 101)
    chain_cache.put_activity(world.db, [row], TIP)
    out = world.get("/api/reports/audit-trail?year=2025").json()
    assert "blocked" not in out, out
    (coin,) = [m for m in out["movements"] if m["kind"] == "received"]
    assert "event" not in coin
    assert (coin["outpoint"], coin["account"], coin["on"], coin["sats"]) == (
        f"{tx.txid}:0",
        world.wallet,
        "2025-02-01",
        700,
    )
    assert coin["draws"] == [{"lot": str(pooled), "sats": 700, "outpoint": f"{tx.txid}:0"}]
    assert coin["txid"] == tx.txid  # its outpoint's transaction, not "none recorded"
    assert out["pool"] == []


def test_holdings_show_a_received_coins_pool_draws_as_held_466(world: World) -> None:
    """A coin from outside, before the wallet's tracking start, draws 700 sats of the pool's lot; a spend
    of 400 of it then leaves the lot 600 (300 in the pool, 300 on the change). A draw changes no holding:
    before the coin's block and after it, before the spend, the lot holds all of it (ADR 0041 §4)."""
    tracing.set_tracking_start(world.db, world.wallet, datetime(2025, 6, 1, tzinfo=UTC), at=NOW)
    pooled = world.add("buy", world.wallet, "2025-01-02T12:00:00Z", 1_000, usd="10.00")
    source = TxIn(Outpoint(f"{998:064x}", 0), 0xFFFFFFFD, TxOut(5_000, STRANGER, KEYHASH))
    tx = world._tx("2025-02-01T12:00:00+00:00", [source], [TxOut(700, WALLET_SCRIPT, KEYHASH)])
    row = chain_cache.Activity("receive", WALLET_SCRIPT, tx.txid, 0, 700, tx.blockhash or "", 101)
    chain_cache.put_activity(world.db, [row], TIP)
    coin = TxIn(Outpoint(tx.txid, 0), 0xFFFFFFFD, TxOut(700, WALLET_SCRIPT, KEYHASH))
    sent = world.spend_tx("2025-03-01T12:00:00+00:00", [coin], 400)
    world.add("spend", world.wallet, "2025-03-01T12:00:00Z", 400, usd="20.00", txid=sent)

    def held(out: dict[str, Any]) -> list[tuple[str, int, int, str]]:
        return [(h["lot"], h["account"], h["sats"], h["basis"]) for h in out["rows"]]

    for as_of in ("2025-01-15", "2025-02-15"):  # before the coin's block, then before the spend
        before = world.get(f"/api/reports/holdings?as_of={as_of}").json()
        assert "blocked" not in before, before
        assert held(before) == [(str(pooled), world.wallet, 1_000, "10.00")], as_of
    after = world.get("/api/reports/holdings?as_of=2025-03-15").json()
    assert "blocked" not in after, after
    assert held(after) == [(str(pooled), world.wallet, 600, "6.00")]


def consolidate(world: World) -> tuple[int, Tx]:
    """A buy withdrawn as one coin, then a transaction no event records moving it back to the wallet
    (a consolidation), as the chain sync records the spend: the buy, and the transaction."""
    buy, coin = world.buy("2025-01-02T12:00:00+00:00", 1_000, "10.00")
    tx = world._tx("2025-02-01T12:00:00+00:00", [coin], [TxOut(990, WALLET_SCRIPT, KEYHASH)])
    assert coin.prevout is not None
    height = 100 + int(tx.txid, 16)
    rows = [
        chain_cache.Activity(
            "spend", WALLET_SCRIPT, tx.txid, 0, 1_000, tx.blockhash or "", height, coin.prevout
        )
    ]
    chain_cache.put_activity(world.db, rows, TIP)
    return buy, tx


def test_the_audit_trail_shows_a_transaction_no_event_records_by_its_txid_adr0041(world: World) -> None:
    """A consolidation moves the coin's lot to the new coin within its wallet: the trail names it by its
    transaction, never by an engine id (T-503)."""
    _buy, tx = consolidate(world)
    out = world.get("/api/reports/audit-trail?year=2025").json()
    assert "blocked" not in out, out
    (moved,) = [m for m in out["movements"] if "transaction" in m]
    assert "event" not in moved and "outpoint" not in moved
    assert (moved["transaction"], moved["txid"], moved["account"], moved["on"], moved["sats"]) == (
        tx.txid,
        tx.txid,
        world.wallet,
        "2025-02-01",
        1_000,
    )
    # a move within the wallet: no disposal, no lot leaving it; the coins chose its lots
    assert (moved["kind"], moved["method"], moved["allocations"], moved["moves"]) == (
        "wallet_tx",
        "coins",
        [],
        [],
    )


def test_the_audit_trail_shows_where_a_fee_basis_went_293() -> None:
    """A consolidation's fee sats whose basis joined another lot, and a wallet gift's, whose basis isn't
    recovered (`onto` null), as the trail's JSON shows them (ADR 0043)."""
    from datetime import UTC, date, datetime  # noqa: PLC0415 - this test's own
    from decimal import Decimal  # noqa: PLC0415 - this test's own

    from coinacct.api import app as api  # noqa: PLC0415 - its movement serializer
    from coinacct.tax import engine, reports  # noqa: PLC0415 - the trail's types

    at = datetime(2025, 3, 1, 12, tzinfo=UTC)
    tx = engine.WalletTx("tx1", "1", date(2025, 3, 1), at, "t1", (engine.Spent("a:0", 1_000, "1"),), (), None)
    fees = (
        engine.FeeBasis("tx1", "L1", 100, Decimal("10.00"), Decimal("8.00"), "L2"),
        engine.FeeBasis("g", "L3", 50, Decimal("1.50"), None, None),
    )
    shown = api._movement(reports.Movement(tx, "wallet_tx", method="coins", txid="t1", fees=fees))
    assert shown["fees"] == [
        {"lot": "L1", "sats": 100, "basis": "10.00", "loss_basis": "8.00", "onto": "L2", "kept": False},
        {"lot": "L3", "sats": 50, "basis": "1.50", "loss_basis": None, "onto": None, "kept": False},
    ]


def _mark() -> ledger_service.AfterTheFact:
    return ledger_service.AfterTheFact(
        12,
        "2025-03-01T00:00:00+00:00",
        "link",
        "aa" * 32 + ":0",
        "bb" * 32,
        datetime(2025, 2, 1, 12, tzinfo=UTC),
    )


def test_every_report_marks_coin_tracing_records_entered_after_the_fact_adr0041(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0041 §5, as ADR 0050 amends it: the ledger's after-the-fact marks reach every report's
    envelope, built or blocked (the marks themselves: `unit/services/test_ledger_after_the_fact.py`)."""
    ids = _sales(world)
    # the fixture's links were entered after their coins were spent, but each is its link's first row:
    # a first entry, never marked (ADR 0050)
    assert world.get(ROUTES[0]).json()["after_the_fact"] == []
    # removed and entered again, after the spend: both rows change the link, and both are marked
    coin_a = f"{1:064x}"  # the first coin the fixture cached
    tracing.remove_link(world.db, ids["wa"], coin_a, 0, at=NOW)
    tracing.add_link(world.db, ids["wa"], tracing.Link(coin_a, 0, 1_000), at=NOW)
    changed = world.get(ROUTES[0]).json()["after_the_fact"]
    assert [(m["kind"], m["subject"]) for m in changed] == [("link", f"{coin_a}:0")] * 2
    assert changed[0]["log"] + 1 == changed[1]["log"]  # the removal, then the link entered again
    monkeypatch.setattr(ledger_service, "after_the_fact", lambda _log, _chain, _covered: (_mark(),))
    shown = {
        "log": 12,
        "at": "2025-03-01T00:00:00+00:00",
        "kind": "link",
        "subject": "aa" * 32 + ":0",
        "txid": "bb" * 32,
        "coin_at": "2025-02-01T12:00:00+00:00",
    }
    for route in ROUTES:
        assert world.get(route).json()["after_the_fact"] == [shown], route
    world.add(
        "gift_in", world.wallet, "2024-01-02T12:00:00Z", 1_000, fmv="10.00", donor_acquired="2020-01-01"
    )
    for route in ROUTES:
        out = world.get(route).json()
        assert "blocked" in out and out["after_the_fact"] == [shown], route
