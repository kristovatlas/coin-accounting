"""The report export routes (PLAN §8, M7; ADR 0045; architecture §6; T-702, T-108, T-403, T-503, T-507)."""

from __future__ import annotations

import csv
import io
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from coinacct.api import runtime
from coinacct.api.app import create_app
from coinacct.api.session import Sessions
from coinacct.domain.chain import Outpoint, TxIn, TxOut
from coinacct.domain.secret import Secret
from coinacct.services import ledger as ledger_service
from coinacct.services.events import Events
from coinacct.services.exports import Exports
from coinacct.services.ledger import Ledger
from coinacct.services.lifecycle import Shutdown
from coinacct.services.reports import FORK_SUGGESTED, GIFT_SUGGESTED, Reports
from coinacct.services.startup import NodeStatus
from coinacct.storage import accounts as ac
from coinacct.storage import chain_cache, tracing
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.storage.exports import STOPPING
from coinacct.tax.reports import NOT_RECORDED
from tests.unit.api.test_opening_allocation_api import traced_opening
from tests.unit.api.test_reports_api import (
    EXCHANGE_SCRIPT,
    KEYHASH,
    NOW,
    STRANGER,
    TIP,
    TOKEN,
    WALLET_SCRIPT,
    World,
    _mark,
    consolidate,
)

from .asgi import PORT, call

AT = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)  # the export's clock


class Exporting(World):
    """The reports' world, served with the export routes, a fixed clock and a shutdown switch."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.data = open_data_dir(str(tmp_path / "data"))
        self.stopping = False
        reader = lambda: open_reader(self.data)  # noqa: E731 - one opener for both services
        self.app = create_app(
            port=PORT,
            sessions=Sessions(TOKEN),
            status=lambda: NodeStatus(online=False, chain="regtest", reasons=()),
            on_quit=lambda: None,
            events=Events(self.db, reader, now=lambda: NOW),
            reports=Reports(Ledger(reader)),
            exports=Exports(self.data, lambda: self.stopping, clock=lambda: AT),
        )
        session = call(self.app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
        self.auth = {"Authorization": f"Bearer {session}"}

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return call(self.app, "POST", path, headers=self.auth, json_body=body)

    def exported(self) -> list[str]:
        return sorted(os.listdir(self.data.root / "exports"))

    def sale(self) -> int:
        """A 2025 buy and a sale at a loss on the exchange (which issues a 1099-DA: box H, short)."""
        self.add("buy", self.exchange, "2025-01-02T12:00:00Z", 100_000, usd="50.00")
        return self.add("sell", self.exchange, "2025-03-01T12:00:00Z", 40_000, usd="12.50")


@pytest.fixture
def w(tmp_path: Path) -> Iterator[Exporting]:
    world = Exporting(tmp_path)
    yield world
    world.db.close()


def _parts(text: str) -> list[list[list[str]]]:
    """The export's CSV parts, each parsed with its header."""
    return [list(csv.reader(io.StringIO(part))) for part in text.split("\r\n\r\n")]


def test_the_8949_export_is_written_under_the_apps_name_with_its_envelope_t503(w: Exporting) -> None:
    sale = w.sale()
    reply = w.post("/api/exports/8949", {"year": "2025"})
    assert reply.status == 201, reply.body
    assert reply.json() == {"name": "form-8949-2025-20261129t120000z.csv"}
    assert w.exported() == ["form-8949-2025-20261129t120000z.csv"]
    text = (w.data.root / "exports" / reply.json()["name"]).read_bytes().decode("utf-8")
    rows, totals, late, envelope = _parts(text)
    assert late == [_LATE]  # no late choice: the part's header alone
    assert rows[0][:7] == [
        "box",
        "description",
        "date_acquired",
        "date_sold",
        "proceeds",
        "cost_basis",
        "gain_or_loss",
    ]
    (row,) = rows[1:]
    assert row[:9] == [
        "H",
        "0.00040000 BTC",
        "2025-01-02",
        "2025-03-01",
        "12.50",
        "20.00",
        "-7.50",
        "short",
        str(sale),
    ]
    assert '-7.50,"short"' in text  # numbers unquoted, a negative gain kept as a number (T-702)
    assert totals[1] == ["H", "1", "12.50", "20.00", "-7.50"]
    fields = dict((k, v) for k, v in envelope[1:] if k not in {"position", "unsupported", "may_apply"})
    shown = w.get("/api/reports/8949?year=2025").json()
    assert fields["tax_year"] == "2025"
    assert (fields["time_zone"], fields["confirmations"]) == (
        shown["settings"]["time_zone"],
        str(shown["settings"]["confirmations"]),
    )
    assert (fields["input_hash"], fields["ruleset"], fields["app_version"]) == (
        shown["input_hash"],
        shown["ruleset"],
        shown["app_version"],
    )
    assert fields["input_hash_format"] == str(shown["input_hash_format"])
    assert [v for k, v in envelope[1:] if k == "position"] == shown["positions"]
    assert [v for k, v in envelope[1:] if k == "unsupported"] == shown["unsupported"]
    assert [v for k, v in envelope[1:] if k == "may_apply"] == shown["suggested"]


def test_two_exports_in_one_second_get_two_names_never_one_over_the_other(w: Exporting) -> None:
    w.sale()
    names = [w.post("/api/exports/summary", {"year": "2025"}).json()["name"] for _ in range(3)]
    assert names == [
        "year-summary-2025-20261129t120000z.csv",
        "year-summary-2025-20261129t120000z-2.csv",
        "year-summary-2025-20261129t120000z-3.csv",
    ]
    assert w.exported() == sorted(names)


def test_a_download_is_the_file_itself_and_writes_nothing_t108(w: Exporting) -> None:
    w.sale()
    reply = w.post("/api/exports/income/download", {"year": "2025"})
    assert reply.status == 200, reply.body
    assert reply.headers["content-type"] == "text/csv; charset=utf-8"
    assert reply.headers["content-disposition"] == 'attachment; filename="income-2025-20261129t120000z.csv"'
    assert reply.headers["cache-control"] == "no-store"  # the security layer's, on every reply
    rows, total, _, _ = _parts(reply.body.decode("utf-8"))
    assert rows == [["event", "received", "sats", "fmv_usd"]]  # no income in 2025
    assert total == [["total_usd"], ["0.00"]]
    assert w.exported() == []


def test_holdings_export_takes_a_date(w: Exporting) -> None:
    # sale()'s events, the buy's id kept: 100,000 sats for $50.00, 40,000 of them sold
    buy = w.add("buy", w.exchange, "2025-01-02T12:00:00Z", 100_000, usd="50.00")
    w.add("sell", w.exchange, "2025-03-01T12:00:00Z", 40_000, usd="12.50")
    reply = w.post("/api/exports/holdings", {"as_of": "2025-12-31"})
    assert reply.status == 201, reply.body
    assert reply.json() == {"name": "holdings-2025-12-31-20261129t120000z.csv"}
    rows, _, envelope = _parts((w.data.root / "exports" / reply.json()["name"]).read_bytes().decode("utf-8"))
    assert rows == [
        ["lot", "account", "acquired", "sats", "basis", "loss_basis", "loss_from", "term", "loss_term"],
        # what is left of the lot: 60,000 sats, 60% of $50.00; no loss basis: empty, not "None"; held
        # under a year on 2025-12-31
        [str(buy), str(w.exchange), "2025-01-02", "60000", "30.00", "", "", "short", ""],
    ]
    assert ["as_of", "2025-12-31"] in envelope


def test_the_audit_trail_exports_as_json_the_routes_reply_and_as_csv(w: Exporting) -> None:
    sale = w.sale()
    reply = w.post("/api/exports/audit-trail", {"year": "2025", "format": "json"})
    assert reply.status == 201, reply.body
    name = reply.json()["name"]
    assert name == "audit-trail-2025-20261129t120000z.json"
    assert (
        json.loads((w.data.root / "exports" / name).read_text())
        == w.get("/api/reports/audit-trail?year=2025").json()
    )
    as_csv = w.post("/api/exports/audit-trail/download", {"year": "2025"})
    parts, differs, pool, unrecorded, _, _ = _parts(as_csv.body.decode("utf-8"))
    assert len(differs) == 1  # no opening allocation, so only the header
    assert pool == [["pool_account", "pool_lot", "sats"]]  # no coin-traced wallet's lot is left over
    assert unrecorded == [["not_recorded"], *([line] for line in NOT_RECORDED)]
    rows = [dict(zip(parts[0], r, strict=True)) for r in parts[1:]]
    assert [
        (r["event"], r["kind"], r["leaving_kind"], r["sats"], r["basis"], r["proceeds"])
        for r in rows
        if r["part"] == "allocation"
    ] == [(str(sale), "sell", "", "40000", "20.00", "12.50")]


def test_the_audit_trail_csv_names_a_wallet_transactions_leaving_kind_adr0041(w: Exporting) -> None:
    """A spend from a coin-traced wallet is a wallet transaction: its row names the leaving event's kind
    and the transaction's txid (T-503)."""
    _, coin = w.buy("2025-01-02T12:00:00+00:00", 1_000, "10.00")
    sent = w.spend_tx("2025-02-01T12:00:00+00:00", [coin], 1_000)
    spend = w.add("spend", w.wallet, "2025-02-01T12:00:00Z", 1_000, usd="9.00", txid=sent)
    reply = w.post("/api/exports/audit-trail/download", {"year": "2025"})
    assert reply.status == 200, reply.body
    parts, *_ = _parts(reply.body.decode("utf-8"))
    rows = [dict(zip(parts[0], r, strict=True)) for r in parts[1:]]
    assert [
        (r["kind"], r["leaving_kind"], r["txid"], r["part"]) for r in rows if r["event"] == str(spend)
    ] == [("wallet_tx", "spend", sent, "allocation")]


def test_the_audit_trail_csv_names_a_received_coin_by_its_outpoint_adr0041(w: Exporting) -> None:
    """A coin from outside names no stored event: its rows leave `event` empty and give its outpoint,
    as the JSON trail does, with its draws from the pool (T-503)."""
    tracing.set_tracking_start(w.db, w.wallet, datetime(2025, 6, 1, tzinfo=UTC), at=NOW)
    pooled = w.add("buy", w.wallet, "2025-01-02T12:00:00Z", 700, usd="7.00")
    source = TxIn(Outpoint(f"{998:064x}", 0), 0xFFFFFFFD, TxOut(5_000, STRANGER, KEYHASH))
    tx = w._tx("2025-02-01T12:00:00+00:00", [source], [TxOut(700, WALLET_SCRIPT, KEYHASH)])
    row = chain_cache.Activity("receive", WALLET_SCRIPT, tx.txid, 0, 700, tx.blockhash or "", 101)
    chain_cache.put_activity(w.db, [row], TIP)
    reply = w.post("/api/exports/audit-trail/download", {"year": "2025"})
    assert reply.status == 200, reply.body
    parts, *_ = _parts(reply.body.decode("utf-8"))
    rows = [dict(zip(parts[0], r, strict=True)) for r in parts[1:]]
    assert [
        (r["event"], r["outpoint"], r["txid"], r["part"], r["lot"], r["into"], r["sats"])
        for r in rows
        if r["kind"] == "received"
    ] == [("", f"{tx.txid}:0", tx.txid, "drawn", str(pooled), f"{tx.txid}:0", "700")]
    assert all(r["outpoint"] == "" for r in rows if r["kind"] != "received")


def test_the_audit_trail_csv_names_a_transaction_no_event_records_by_its_txid_adr0041(w: Exporting) -> None:
    """Its rows leave `event` empty (it names no stored event) and give its txid (T-503)."""
    _buy, tx = consolidate(w)
    reply = w.post("/api/exports/audit-trail/download", {"year": "2025"})
    assert reply.status == 200, reply.body
    parts, *_ = _parts(reply.body.decode("utf-8"))
    rows = [dict(zip(parts[0], r, strict=True)) for r in parts[1:]]
    mine = [r for r in rows if r["txid"] == tx.txid]
    assert mine and all((r["event"], r["kind"]) == ("", "wallet_tx") for r in mine)
    assert not [r for r in rows if r["event"].startswith("cx")]


_LATE = [
    "late_event",
    "identified_at",
    "replayed",
    "standing_part",
    "lot",
    "into",
    "sats",
    "basis",
    "acquired",
    "proceeds",
    "to_account",
    "disposed",
    "term",
    "rule",
]


def test_the_audit_trail_csv_carries_what_the_json_trail_shows_t503(w: Exporting) -> None:
    """The CSV audit trail has each part's account, fee carry and the choice behind it, and every
    late choice with the standing method's figures (ADR 0008 §4, ADR 0040, ADR 0043), as the JSON
    trail does. The scenario is the JSON route's: a wallet's deposit whose 1-sat fee carries b's
    basis onto a's moved part, then a late choice of c on the exchange."""
    exchange = ac.add_entity(w.db, "Another exchange", "exchange")
    x = ac.add_tax_account(w.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    a, coin_a = w.buy("2024-01-02T12:00:00+00:00", 1_000, "10.00")
    b, coin_b = w.buy("2024-02-02T12:00:00+00:00", 1, "1.00")
    c = w.add("buy", x, "2025-01-05T12:00:00Z", 500, usd="40.00")
    sent = w.spend_tx("2025-02-01T12:00:00+00:00", [coin_a, coin_b], 1_000, to=EXCHANGE_SCRIPT, fee=1)
    deposit = w.add("deposit", w.wallet, "2025-02-01T12:00:00Z", 1_001, to=x, fee_sats=1, txid=sent)
    sale = w.add("sell", x, "2025-03-01T12:00:00Z", 500, usd="30.00")
    w.identify(sale, (c, 500))
    reply = w.post("/api/exports/audit-trail/download", {"year": "2025"})
    assert reply.status == 200, reply.body
    parts, _, _, _, late, envelope = _parts(reply.body.decode("utf-8"))
    rows = {(r["event"], r["part"]): r for r in (dict(zip(parts[0], v, strict=True)) for v in parts[1:])}
    moved = rows[(str(deposit), "moved")]
    assert (moved["account"], moved["kind"], moved["leaving_kind"], moved["into"]) == (
        str(w.wallet),
        "wallet_tx",
        "deposit",
        f"{a}@{deposit}",
    )
    assert (moved["basis"], moved["carried_fee"], moved["carried_from"]) == ("11.00", "1", str(b))
    # the transfer's destination and fee, and the moved part's account: where the coins went
    assert (moved["to_account"], moved["fee_sats"], moved["part_account"]) == (str(x), "1", str(x))
    sold = rows[(str(sale), "allocation")]
    assert (sold["account"], sold["method"], sold["picks"], sold["identified_at"]) == (
        str(x),
        "specific_identification",
        f"{c}:500",
        NOW,
    )
    assert (sold["late_choice"], sold["stale_choice"], sold["standing_order"], sold["carried_fee"]) == (
        "yes",
        "no",
        "no",
        "0",
    )
    assert (sold["dropped_picks"], sold["dropped_at"], sold["ignored_by_automatic"]) == ("", "", "no")
    shown_sale = next(
        m for m in w.get("/api/reports/audit-trail?year=2025").json()["movements"] if m["event"] == sale
    )
    _same_allocation(sold, shown_sale["allocations"][0])
    assert late == [
        _LATE,
        [
            str(sale),
            NOW,
            "yes",
            "allocation",
            f"{a}@{deposit}",
            "",
            "500",
            "5.50",
            "2024-01-02",
            "30.00",
            "",
            "2025-03-01",
            "long",
            "cost",
        ],
    ]
    assert ["late_choice", f"event {sale}"] in envelope
    shown = w.get("/api/reports/audit-trail?year=2025").json()
    assert shown["late"][0]["standing"][0]["basis"] == "5.50"  # the CSV's figures are the JSON's
    form = w.post("/api/exports/8949/download", {"year": "2025"})
    rows_8949, _, late_8949, _ = _parts(form.body.decode("utf-8"))
    row = dict(zip(rows_8949[0], rows_8949[1], strict=True))
    assert (row["event"], row["late_choice"], row["late_replayed"]) == (str(sale), "yes", "yes")
    assert late_8949 == late  # every report carries every late warning


def _same_allocation(row: dict[str, str], part: dict[str, Any]) -> None:
    """An allocation's CSV row says what the JSON trail's part says (T-503)."""
    yes = {True: "yes", False: "no"}
    assert (row["disposed"], row["term"], row["rule"]) == (
        part["disposed"],
        "long" if part["long_term"] else "short",
        part["rule"],
    )
    assert (row["lot_basis"], row["lot_loss_basis"]) == (
        part["lot_basis"] or "",
        part["lot_loss_basis"] or "",
    )
    assert (row["inherited"], row["bought"]) == (yes[part["inherited"]], yes[part["bought"]])
    assert (row["basis"], row["proceeds"], row["acquired"]) == (
        part["basis"],
        part["proceeds"],
        part["acquired"],
    )


def test_a_received_gifts_csv_rows_carry_the_donors_date_and_the_dual_basis_t503(w: Exporting) -> None:
    """A received gift's lot takes the donor's date (ADR 0011), and the CSV says so, as the JSON trail
    does: the acquisition's `acquired` is the donor's date, beside its FMV; the sale's row names the
    basis rule the engine applied and the lot's bases."""
    gift = w.add(
        "gift_in",
        w.exchange,
        "2025-01-02T12:00:00Z",
        1_000,
        usd="10.00",
        fmv="8.00",
        donor_acquired="2020-01-01",
    )
    sale = w.add("sell", w.exchange, "2025-03-01T12:00:00Z", 1_000, usd="5.00")
    reply = w.post("/api/exports/audit-trail/download", {"year": "2025"})
    assert reply.status == 200, reply.body
    parts, *_ = _parts(reply.body.decode("utf-8"))
    rows = {(r["event"], r["part"]): r for r in (dict(zip(parts[0], v, strict=True)) for v in parts[1:])}
    got = rows[(str(gift), "acquired")]
    assert (got["on"], got["acquired"], got["fmv"], got["donor_acquired"], got["donor_always_long"]) == (
        "2025-01-02",
        "2020-01-01",  # the lot's date, not the day it was received
        "8.00",
        "2020-01-01",
        "no",
    )
    shown = {m["event"]: m for m in w.get("/api/reports/audit-trail?year=2025").json()["movements"]}
    assert (shown[gift]["fmv"], shown[gift]["donor_acquired"]) == ("8.00", "2020-01-01")
    sold = rows[(str(sale), "allocation")]
    _same_allocation(sold, shown[sale]["allocations"][0])
    # a loss below the FMV takes the FMV basis, and with it a holding period from the gift (ADR 0011)
    assert (sold["term"], sold["rule"], sold["lot_loss_basis"]) == ("short", "fmv_at_gift", "8.00")


def test_the_csv_lists_the_situations_the_data_suggests_as_the_json_does_t507(w: Exporting) -> None:
    """A buy before 2017-18's forks and a gift worth more than the donor's basis: the JSON envelope and
    the CSV's `may_apply` rows carry both warnings, in the same order, as written."""
    w.add("buy", w.exchange, "2017-03-01T12:00:00Z", 1_000, usd="10.00")
    w.add(
        "gift_in",
        w.exchange,
        "2025-01-02T12:00:00Z",
        1_000,
        usd="10.00",
        fmv="12.00",
        donor_acquired="2020-01-01",
    )
    w.sale()
    shown = w.get("/api/reports/8949?year=2025").json()
    assert shown["suggested"] == [FORK_SUGGESTED, GIFT_SUGGESTED]
    reply = w.post("/api/exports/8949/download", {"year": "2025"})
    assert reply.status == 200, reply.body
    *_, envelope = _parts(reply.body.decode("utf-8"))
    assert [v for k, v in envelope[1:] if k == "may_apply"] == [FORK_SUGGESTED, GIFT_SUGGESTED]


def test_a_csv_export_names_each_choice_automatic_mode_set_aside_adr0021(w: Exporting) -> None:
    """The envelope lists each stored choice automatic mode didn't use, as the JSON envelope's
    `automatic` does (ADR 0021 §1)."""
    w.sale()
    buy = w.add("buy", w.exchange, "2025-01-03T12:00:00Z", 100_000, usd="60.00")
    sale = w.add("sell", w.exchange, "2025-04-01T12:00:00Z", 1_000, usd="1.00")
    w.identify(sale, (buy, 1_000))
    shown = w.get("/api/reports/8949?year=2025").json()
    assert shown["automatic"] == [sale]
    reply = w.post("/api/exports/8949/download", {"year": "2025"})
    *_, envelope = _parts(reply.body.decode("utf-8"))
    assert [v for k, v in envelope[1:] if k == "automatic_unused_choice"] == [f"event {sale}"]


_EXPORT_PARAM = "holdings take as_of (YYYY-MM-DD) and every other report a year (YYYY), not both"


@pytest.mark.parametrize(
    ("path", "body", "error"),
    [
        (  # JSON is the audit trail's only
            "/api/exports/8949",
            {"year": "2025", "format": "json"},
            "only the audit trail is exported as JSON; every report is exported as CSV",
        ),
        ("/api/exports/holdings", {"year": "2025"}, _EXPORT_PARAM),  # holdings take a date
        ("/api/exports/8949", {"as_of": "2025-12-31"}, _EXPORT_PARAM),  # every other report a year
        ("/api/exports/8949", {"year": "2025", "as_of": "2025-12-31"}, _EXPORT_PARAM),
        ("/api/exports/8949", {}, _EXPORT_PARAM),
        (  # outside the rule sets
            "/api/exports/8949",
            {"year": "1999"},
            "a tax year is a whole number from 2013 to 2026",
        ),
        ("/api/exports/holdings", {"as_of": "2025-02-30"}, "as_of is a date, YYYY-MM-DD"),
    ],
)
def test_a_bad_export_request_is_a_fixed_refusal_and_writes_nothing(
    w: Exporting, path: str, body: dict[str, Any], error: str
) -> None:
    reply = w.post(path, body)
    assert reply.status == 422, reply.body
    assert reply.json() == {"error": error}
    assert w.exported() == []


@pytest.mark.parametrize("body", [{"year": "2025", "name": "../x.csv"}, {"year": "2025", "format": "xlsx"}])
def test_an_export_takes_no_name_or_other_field_from_the_request_t401(
    w: Exporting, body: dict[str, Any]
) -> None:
    reply = w.post("/api/exports/8949", body)
    assert reply.status == 422
    assert reply.json() == {"error": "invalid request"}  # the model's fixed refusal, never the name
    assert w.post("/api/exports/../8949", {"year": "2025"}).status == 404
    assert w.exported() == []


def test_a_blocked_report_isnt_exported_and_says_what_blocks_it(w: Exporting) -> None:
    sale = w.add("sell", w.exchange, "2025-03-01T12:00:00Z", 40_000, usd="12.50")  # no lots to come from
    for path in ("/api/exports/8949", "/api/exports/8949/download"):
        reply = w.post(path, {"year": "2025"})
        assert reply.status == 409, reply.body
        out = reply.json()
        assert out["blocked"] == [
            {"kind": "missing_lots", "event": sale, "sats": 40_000, "proceeds": "12.50"}
        ]
        assert out["input_hash"] == w.get("/api/reports/8949?year=2025").json()["input_hash"]
    assert w.exported() == []


def test_an_export_is_refused_once_shutdown_has_begun_adr0045(w: Exporting) -> None:
    w.sale()
    w.stopping = True
    reply = w.post("/api/exports/8949", {"year": "2025"})
    assert (reply.status, reply.json()) == (503, {"error": STOPPING})
    assert w.exported() == []
    assert os.listdir(w.data.tmp) == []
    # a download writes nothing, so the browser can still have it
    assert w.post("/api/exports/8949/download", {"year": "2025"}).status == 200


def test_the_exports_need_a_session_t104(w: Exporting) -> None:
    for path in ("/api/exports/8949", "/api/exports/8949/download"):
        assert call(w.app, "POST", path, json_body={"year": "2025"}).status == 401
    assert w.exported() == []


def test_the_runtime_serves_the_exports_refused_once_its_shutdown_is_requested_adr0045(
    tmp_path: Path,
) -> None:
    """The runtime gives the export service the shutdown coordinator's `requested` (ADR 0045)."""
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    db = open_db(data)
    record_chain(db, "regtest")
    shutdown = Shutdown(hard_exit=lambda code: None)
    rpc = type("Rpc", (), {"host": "127.0.0.1", "port": 1, "user": "ro-client", "password": Secret("x")})()
    offline = NodeStatus(online=False, chain="regtest", reasons=())
    rt = runtime.build(
        port=PORT,
        bootstrap_token=TOKEN,
        rpc=rpc,
        volume=None,
        db=db,
        allow_unencrypted=True,
        on_claimed=lambda: None,
        check=lambda *a, **k: offline,
        shutdown=shutdown,
        open_reader=lambda: open_reader(data),
        data_dir=data,
    )
    session = call(rt.app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
    auth = {"Authorization": f"Bearer {session}"}
    first = call(rt.app, "POST", "/api/exports/summary", headers=auth, json_body={"year": "2025"})
    assert first.status == 201, first.body
    shutdown.request("a test")
    later = call(rt.app, "POST", "/api/exports/summary", headers=auth, json_body={"year": "2025"})
    assert (later.status, later.json()) == (503, {"error": STOPPING})
    assert os.listdir(data.root / "exports") == [first.json()["name"]]
    db.close()


def test_a_withdrawals_created_lot_names_its_account_in_the_csv_adr0009(w: Exporting) -> None:
    """A withdrawal's unrecorded sats become a lot in the account they left, moved into the wallet:
    the CSV names both accounts and the stated basis and date, as the JSON trail does."""
    withdrawal = w.add(
        "withdrawal",
        w.no_form,
        "2025-02-01T12:00:00Z",
        300,
        to=w.wallet,
        missing_basis="3.00",
        missing_acquired="2023-01-01",
    )
    reply = w.post("/api/exports/audit-trail/download", {"year": "2025"})
    assert reply.status == 200, reply.body
    parts, *_ = _parts(reply.body.decode("utf-8"))
    rows = {(r["event"], r["part"]): r for r in (dict(zip(parts[0], v, strict=True)) for v in parts[1:])}
    lot = f"{withdrawal}@@unrecorded"
    created = rows[(str(withdrawal), "created")]
    assert (created["lot"], created["part_account"], created["basis"], created["acquired"]) == (
        lot,
        str(w.no_form),
        "3.00",
        "2023-01-01",
    )
    assert (created["always_long"], created["loss_basis"], created["loss_from"]) == ("no", "", "")
    assert (created["to_account"], created["missing_basis"], created["missing_acquired"]) == (
        str(w.wallet),
        "3.00",
        "2023-01-01",
    )
    moved = rows[(str(withdrawal), "moved")]
    assert (moved["into"], moved["part_account"]) == (f"{lot}@{withdrawal}", str(w.wallet))


def test_the_audit_trail_csv_lists_an_opening_allocation_s_lots_adr0008(w: Exporting) -> None:
    """An opening allocation's rows: each lot it replaced and each it made (`<id>@<n>`), with no row
    for its stated method, user text the events list shows (T-702)."""
    bought = w.add("buy", w.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    lots = [
        {"sats": 600, "basis": "4.00", "acquired": "2020-06-01"},
        {
            "sats": 400,
            "basis": "6.00",
            "acquired": "2022-06-01",
            "received": "2023-01-01",
            "loss_basis": "5.00",
        },
    ]
    method = "=HYPERLINK(1)"  # escaped, were it exported; it isn't
    body = {"usd": "10.00", "method": method, "lots": lots}
    opening = w.add("opening_allocation_2025", w.exchange, "2025-01-03T12:00:00Z", 1_000, **body)
    reply = w.post("/api/exports/audit-trail/download", {"year": "2025"})
    assert reply.status == 200, reply.body
    assert "HYPERLINK" not in reply.body.decode("utf-8")
    parts, *_ = _parts(reply.body.decode("utf-8"))
    rows = [dict(zip(parts[0], r, strict=True)) for r in parts[1:]]
    assert [
        (
            r["kind"],
            r["part"],
            r["lot"],
            r["sats"],
            r["basis"],
            r["acquired"],
            r["loss_basis"],
            r["loss_from"],
        )
        for r in rows
        if r["event"] == str(opening)
    ] == [
        ("opening_allocation", "replaced", str(bought), "1000", "10.00", "2024-01-02", "", ""),
        ("opening_allocation", "allocated", f"{opening}@1", "600", "4.00", "2020-06-01", "", ""),
        (
            "opening_allocation",
            "allocated",
            f"{opening}@2",
            "400",
            "6.00",
            "2022-06-01",
            "5.00",
            "2023-01-01",
        ),
    ]


def test_the_audit_trail_csv_lists_a_traced_allocation_s_replaced_fragments_adr0041(w: Exporting) -> None:
    """A coin-traced wallet's allocation (`traced_opening`): its replaced rows are the drawn fragment of
    the first buy (600 of its 1,000, at their share of its basis) and the second buy's 300 in the pool,
    then the lots it made, as the JSON trail shows them (T-503, T-509)."""
    first, second, event, _linked, _received = traced_opening(w)
    reply = w.post("/api/exports/audit-trail/download", {"year": "2025"})
    assert reply.status == 200, reply.body
    parts, *_ = _parts(reply.body.decode("utf-8"))
    rows = [dict(zip(parts[0], r, strict=True)) for r in parts[1:]]
    assert [
        (r["kind"], r["part"], r["lot"], r["sats"], r["basis"], r["acquired"])
        for r in rows
        if r["event"] == str(event)
    ] == [
        ("opening_allocation", "replaced", str(first), "600", "6.00", "2024-01-02"),
        ("opening_allocation", "replaced", str(second), "300", "9.00", "2024-02-01"),
        ("opening_allocation", "allocated", f"{event}@1", "300", "9.00", "2023-01-01"),
        ("opening_allocation", "allocated", f"{event}@2", "600", "6.00", "2022-01-01"),
    ]


def test_the_audit_trail_csv_carries_a_late_and_differing_opening_allocation_t508(w: Exporting) -> None:
    """The warnings the JSON trail shows: a late allocation in the envelope, with when it was recorded on
    its row, and the dates whose sats and basis differ from those replaced; a gift without a loss basis
    has no `loss_from`, as the engine's lot."""
    w.add("buy", w.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    sale = w.add("sell", w.exchange, "2025-03-01T12:00:00Z", 400, usd="30.00")
    lots = [{"sats": 1_000, "basis": "10.00", "acquired": "2022-06-01", "received": "2023-01-01"}]
    body = {"usd": "10.00", "method": "by account", "lots": lots}
    opening = w.add("opening_allocation_2025", w.exchange, "2025-03-02T12:00:00Z", 1_000, **body)
    reply = w.post("/api/exports/audit-trail/download", {"year": "2025"})
    assert reply.status == 200, reply.body
    parts, differs, _, _, _, envelope = _parts(reply.body.decode("utf-8"))
    rows = [dict(zip(parts[0], r, strict=True)) for r in parts[1:]]
    head = [r for r in rows if r["event"] == str(opening)]
    assert {r["recorded_at"] for r in head} == {"2025-03-02T12:00:00+00:00"}
    (allocated,) = [r for r in head if r["part"] == "allocated"]
    # no loss basis, so no `loss_from`; when the gift was received is its own column (its FIFO place)
    assert (allocated["loss_basis"], allocated["loss_from"], allocated["received"]) == ("", "", "2023-01-01")
    fields = [tuple(r) for r in envelope[1:]]
    (late,) = [v for f, v in fields if f == "opening_late"]
    assert late.startswith(f"event {opening}: recorded 2025-03-02T12:00:00+00:00, deadline 2025-03-01")
    assert late.endswith(f"(event {sale})")
    table = [dict(zip(differs[0], r, strict=True)) for r in differs[1:]]
    assert {(r["differs_acquired"], r["allocated_sats"], r["replaced_sats"], r["gift"]) for r in table} == {
        ("2022-06-01", "1000", "0", "yes"),
        ("2024-01-02", "0", "1000", "no"),
    }


def test_a_csv_export_names_each_coin_tracing_record_entered_after_the_fact_adr0041(
    w: Exporting, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit trail's envelope lists the ledger's after-the-fact marks in full, as the JSON envelope's
    `after_the_fact` does (ADR 0041 §5). The other reports' CSVs, the files most likely to leave the
    machine, give only how many and their change-log rows: no output or txid."""
    w.sale()
    start = ledger_service.AfterTheFact(
        13,
        "2025-03-02T00:00:00+00:00",
        "tracking_start",
        "4",
        "cc" * 32,
        datetime(2024, 6, 1, 12, tzinfo=UTC),
    )
    monkeypatch.setattr(ledger_service, "after_the_fact", lambda _log, _chain, _covered: (_mark(), start))
    reply = w.post("/api/exports/8949/download", {"year": "2025"})
    body = reply.body.decode("utf-8")
    *_, envelope = _parts(body)
    assert [v for k, v in envelope[1:] if k == "after_the_fact"] == [
        "2 coin tracing record(s) changed after the fact (change log 12, 13): the audit trail names each"
    ]
    assert not any(t in body for t in ("aa" * 32, "bb" * 32, "cc" * 32))
    reply = w.post("/api/exports/audit-trail/download", {"year": "2025"})
    *_, envelope = _parts(reply.body.decode("utf-8"))
    assert [v for k, v in envelope[1:] if k == "after_the_fact"] == [
        f"link change 12 at 2025-03-01T00:00:00+00:00: output {'aa' * 32}:0 was spent by {'bb' * 32}"
        " at 2025-02-01T12:00:00+00:00",
        f"tracking start change 13 at 2025-03-02T00:00:00+00:00: account 4's coin {'cc' * 32} it classifies"
        " arrived at 2024-06-01T12:00:00+00:00",
    ]
