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
from coinacct.domain.secret import Secret
from coinacct.services.events import Events
from coinacct.services.exports import Exports
from coinacct.services.ledger import Ledger
from coinacct.services.lifecycle import Shutdown
from coinacct.services.reports import Reports
from coinacct.services.startup import NodeStatus
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.storage.exports import STOPPING
from tests.unit.api.test_reports_api import NOW, TOKEN, World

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
    rows, totals, envelope = _parts(text)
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
    fields = dict((k, v) for k, v in envelope[1:] if k not in {"position", "unsupported"})
    shown = w.get("/api/reports/8949?year=2025").json()
    assert fields["tax_year"] == "2025"
    assert (fields["input_hash"], fields["ruleset"], fields["app_version"]) == (
        shown["input_hash"],
        shown["ruleset"],
        shown["app_version"],
    )
    assert fields["input_hash_format"] == str(shown["input_hash_format"])
    assert [v for k, v in envelope[1:] if k == "position"] == shown["positions"]
    assert [v for k, v in envelope[1:] if k == "unsupported"] == shown["unsupported"]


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
    rows, total, _ = _parts(reply.body.decode("utf-8"))
    assert rows == [["event", "received", "sats", "fmv_usd"]]  # no income in 2025
    assert total == [["total_usd"], ["0.00"]]
    assert w.exported() == []


def test_holdings_export_takes_a_date(w: Exporting) -> None:
    w.sale()
    reply = w.post("/api/exports/holdings", {"as_of": "2025-12-31"})
    assert reply.status == 201, reply.body
    assert reply.json() == {"name": "holdings-2025-12-31-20261129t120000z.csv"}
    rows, envelope = _parts((w.data.root / "exports" / reply.json()["name"]).read_bytes().decode("utf-8"))
    assert rows[1][3:5] == ["60000", "30.00"]  # what is left of the lot
    assert rows[1][5:7] == ["", ""]  # no loss basis: empty, not "None"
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
    parts, _ = _parts(as_csv.body.decode("utf-8"))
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
    parts, _ = _parts(reply.body.decode("utf-8"))
    rows = [dict(zip(parts[0], r, strict=True)) for r in parts[1:]]
    assert [
        (r["kind"], r["leaving_kind"], r["txid"], r["part"]) for r in rows if r["event"] == str(spend)
    ] == [("wallet_tx", "spend", sent, "allocation")]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/exports/8949", {"year": "2025", "format": "json"}),  # JSON is the audit trail's only
        ("/api/exports/holdings", {"year": "2025"}),  # holdings take a date
        ("/api/exports/8949", {"as_of": "2025-12-31"}),  # every other report a year
        ("/api/exports/8949", {"year": "2025", "as_of": "2025-12-31"}),
        ("/api/exports/8949", {}),
        ("/api/exports/8949", {"year": "1999"}),  # outside the rule sets
        ("/api/exports/holdings", {"as_of": "2025-02-30"}),
    ],
)
def test_a_bad_export_request_is_a_fixed_refusal_and_writes_nothing(
    w: Exporting, path: str, body: dict[str, Any]
) -> None:
    reply = w.post(path, body)
    assert reply.status == 422, reply.body
    assert set(reply.json()) == {"error"}
    assert w.exported() == []


@pytest.mark.parametrize("body", [{"year": "2025", "name": "../x.csv"}, {"year": "2025", "format": "xlsx"}])
def test_an_export_takes_no_name_or_other_field_from_the_request_t401(
    w: Exporting, body: dict[str, Any]
) -> None:
    assert w.post("/api/exports/8949", body).status == 422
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
