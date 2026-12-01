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
from coinacct.services.events import Events
from coinacct.services.exports import Exports
from coinacct.services.ledger import Ledger
from coinacct.services.lifecycle import Shutdown
from coinacct.services.reports import Reports
from coinacct.services.startup import NodeStatus
from coinacct.storage import accounts as ac
from coinacct.storage import block_times, chain_cache, tracing
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.storage.exports import STOPPING
from coinacct.tax.reports import NOT_RECORDED
from tests.unit.api.test_reports_api import (
    EXCHANGE_SCRIPT,
    KEYHASH,
    NOW,
    STRANGER,
    TIP,
    TOKEN,
    WALLET_SCRIPT,
    World,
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

    def trail_csv(self) -> Any:
        """The 2025 audit trail's CSV download, checked to carry every field its JSON route shows (#446)."""
        reply = self.post("/api/exports/audit-trail/download", {"year": "2025"})
        if reply.status == 200:
            parts = _parts(reply.body.decode("utf-8"))
            _every_json_field_has_a_column(self.get("/api/reports/audit-trail?year=2025").json(), parts)
        return reply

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
    fields = dict((k, v) for k, v in envelope[1:] if k not in {"position", "unsupported"})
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
    w.sale()
    reply = w.post("/api/exports/holdings", {"as_of": "2025-12-31"})
    assert reply.status == 201, reply.body
    assert reply.json() == {"name": "holdings-2025-12-31-20261129t120000z.csv"}
    rows, _, envelope = _parts((w.data.root / "exports" / reply.json()["name"]).read_bytes().decode("utf-8"))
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
    as_csv = w.trail_csv()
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
    reply = w.trail_csv()
    assert reply.status == 200, reply.body
    parts, *_ = _parts(reply.body.decode("utf-8"))
    rows = [dict(zip(parts[0], r, strict=True)) for r in parts[1:]]
    assert [
        (r["kind"], r["leaving_kind"], r["txid"], r["part"]) for r in rows if r["event"] == str(spend)
    ] == [("wallet_tx", "spend", sent, "allocation")]


def test_the_audit_trail_csv_shows_the_time_a_late_choice_is_judged_against_561(w: Exporting) -> None:
    """A traced spend runs at its override, and its recorded time is its block time (ADR 0046 §2, §6;
    its coins choose its lots): its row carries both, as the JSON trail does (`trail_csv` compares them)."""
    _, coin = w.buy("2025-01-02T12:00:00+00:00", 1_000, "10.00")
    sent = w.spend_tx("2025-02-01T12:00:00+00:00", [coin], 1_000)
    spend = w.add("spend", w.wallet, "2025-02-01T09:00:00Z", 1_000, usd="9.00", txid=sent)
    block_times.set_block_time(w.db, sent, datetime(2025, 2, 1, 10, 30, tzinfo=UTC), made_at=NOW)
    reply = w.trail_csv()
    assert reply.status == 200, reply.body
    parts, *_ = _parts(reply.body.decode("utf-8"))
    rows = [dict(zip(parts[0], r, strict=True)) for r in parts[1:]]
    assert {(r["event_at"], r["event_recorded_time"]) for r in rows if r["event"] == str(spend)} == {
        ("2025-02-01T10:30:00+00:00", "2025-02-01T12:00:00+00:00")
    }


def test_the_audit_trail_csv_shows_a_moved_arrivals_and_a_sales_recorded_time_561(w: Exporting) -> None:
    """A withdrawal moved to its coin runs at the coin's override, judged against the earlier of its
    stored and block times; an off-chain sale's recorded time is its moment (ADR 0046 §2, §3, §6)."""
    w.add("buy", w.exchange, "2025-01-02T12:00:00Z", 2_000, usd="20.00")
    out_of_x = w.add("withdrawal", w.exchange, "2025-02-01T12:30:00Z", 1_000, to=w.wallet)
    coin = w.coin(out_of_x, "2025-02-01T12:00:00+00:00", 1_000)
    w.spend_tx("2025-02-01T12:10:00+00:00", [coin], 1_000)
    assert coin.prevout is not None
    block_times.set_block_time(w.db, coin.prevout.txid, datetime(2025, 2, 1, 11, 30, tzinfo=UTC), made_at=NOW)
    sale = w.add("sell", w.exchange, "2025-03-01T12:00:00Z", 1_000, usd="30.00")
    reply = w.trail_csv()
    assert reply.status == 200, reply.body
    parts, *_ = _parts(reply.body.decode("utf-8"))
    rows = [dict(zip(parts[0], r, strict=True)) for r in parts[1:]]
    shown = {
        (r["event"], r["event_at"], r["event_recorded_time"])
        for r in rows
        if r["event"] in (str(out_of_x), str(sale))
    }
    assert shown == {
        (str(out_of_x), "2025-02-01T11:30:00+00:00", "2025-02-01T12:00:00+00:00"),
        (str(sale), "2025-03-01T12:00:00+00:00", "2025-03-01T12:00:00+00:00"),
    }


def test_the_audit_trail_csv_names_a_received_coin_by_its_outpoint_adr0041(w: Exporting) -> None:
    """A coin from outside names no stored event: its rows leave `event` empty and give its outpoint,
    as the JSON trail does, with its draws from the pool (T-503)."""
    tracing.set_tracking_start(w.db, w.wallet, datetime(2025, 6, 1, tzinfo=UTC), at=NOW)
    pooled = w.add("buy", w.wallet, "2025-01-02T12:00:00Z", 700, usd="7.00")
    source = TxIn(Outpoint(f"{998:064x}", 0), 0xFFFFFFFD, TxOut(5_000, STRANGER, KEYHASH))
    tx = w._tx("2025-02-01T12:00:00+00:00", [source], [TxOut(700, WALLET_SCRIPT, KEYHASH)])
    row = chain_cache.Activity("receive", WALLET_SCRIPT, tx.txid, 0, 700, tx.blockhash or "", 101)
    chain_cache.put_activity(w.db, [row], TIP)
    reply = w.trail_csv()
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
    reply = w.trail_csv()
    assert reply.status == 200, reply.body
    parts, *_ = _parts(reply.body.decode("utf-8"))
    rows = [dict(zip(parts[0], r, strict=True)) for r in parts[1:]]
    mine = [r for r in rows if r["txid"] == tx.txid]
    assert mine and all((r["event"], r["kind"]) == ("", "wallet_tx") for r in mine)
    assert not [r for r in rows if r["event"].startswith("cx")]


# Each key of the JSON trail's movements, and of their parts, and the CSV column that carries it (#446).
# A key the JSON route shows that isn't named here fails every audit-trail export test, so a field
# added to one can't be left out of the other. A list of parts is a `part` column's rows.
_MOVEMENT_COLUMNS: dict[str, str] = {
    "kind": "kind",
    "event": "event",
    "outpoint": "outpoint",  # a received coin's
    "transaction": "txid",  # a transaction no stored event names: its txid names it
    "account": "account",
    "on": "on",
    "at": "event_at",
    "recorded_time": "event_recorded_time",
    "sats": "event_sats",
    "proceeds": "event_proceeds",
    "basis": "basis",  # an acquisition's: its own row's
    "fmv": "fmv",
    "donor_acquired": "donor_acquired",
    "donor_always_long": "donor_always_long",
    "recorded_at": "recorded_at",
    "picks": "picks",
    "identified_at": "identified_at",
    "to": "to_account",
    "fee_sats": "fee_sats",
    "missing_basis": "missing_basis",
    "missing_acquired": "missing_acquired",
    "txid": "txid",
    "leaving_kind": "leaving_kind",
    "method": "method",
    "late": "late_choice",  # and the `late` part's rows
    "stale": "stale_choice",
    "dropped_picks": "dropped_picks",
    "dropped_at": "dropped_at",
    "ignored_by_automatic": "ignored_by_automatic",
    "standing_order": "standing_order",
    "block_time": "block_time",
    "block_time_override": "block_time_override",
}
_PART_LISTS = {"allocations", "gifts", "moves", "created", "replaced", "draws", "lots"}
_PART_COLUMNS: dict[str, str] = {
    "lot": "lot",
    "sats": "sats",
    "basis": "basis",
    "unknown_basis": "basis",  # shown as an empty basis
    "acquired": "acquired",
    "event": "event",
    "proceeds": "proceeds",
    "disposed": "disposed",
    "long_term": "term",
    "rule": "rule",
    "lot_basis": "lot_basis",
    "lot_loss_basis": "lot_loss_basis",
    "inherited": "inherited",
    "bought": "bought",
    "carried_fee": "carried_fee",
    "carried_from": "carried_from",
    "always_long": "always_long",
    "into": "into",
    "outpoint": "into",  # a draw's: the coin it went onto
    "to": "part_account",
    "account": "part_account",
    "loss_basis": "loss_basis",
    "loss_from": "loss_from",
    "received": "received",
}
_LATE_COLUMNS: dict[str, str] = {
    "event": "late_event",
    "identified_at": "identified_at",
    "replayed": "replayed",
}
_STANDING_COLUMNS = _PART_COLUMNS | {"event": "late_event", "to": "to_account"}
# The trail's other lists, each its own CSV part (#563), and its keys and the parts that carry them:
# a key the JSON trail gains that isn't named here fails every audit-trail export test.
_DIFFERS_COLUMNS: dict[str, str] = {
    "acquired": "differs_acquired",
    "always_long": "always_long",
    "loss_from": "loss_from",
    "fifo": "fifo_place",
    "gift": "gift",
    "unknown": "unknown_basis_replaced",
    "allocated_sats": "allocated_sats",
    "allocated_basis": "allocated_basis",
    "allocated_loss_basis": "allocated_loss_basis",
    "replaced_sats": "replaced_sats",
    "replaced_basis": "replaced_basis",
    "replaced_loss_basis": "replaced_loss_basis",
}
_POOL_COLUMNS: dict[str, str] = {"account": "pool_account", "lot": "pool_lot", "sats": "sats"}
# the trail's top-level keys: each list has its own CSV part, compared above and below; the rest are
# the envelope's, compared row by row with the envelope part (`_envelope_rows`)
_TRAIL_KEYS = {
    "movements",
    "opening_differs",
    "pool",
    "not_recorded",
    "late",
    "tax_year",
    "replay_stopped",
    "positions",
    "stale",
    "automatic",
    "opening_late",
    "app_version",
    "ruleset",
    "settings",
    "input_hash",
    "input_hash_format",
    "unsupported",
}


def _stopped_at(stopped: int | dict[str, str]) -> str:
    """The JSON's name for where a replay stopped, or what set a deadline, as the CSV writes it."""
    if isinstance(stopped, int):
        return f"event {stopped}"
    assert set(stopped) in ({"outpoint"}, {"transaction"}), stopped  # a key the CSV doesn't carry fails
    if "outpoint" in stopped:
        return f"received coin {stopped['outpoint']}"
    return f"transaction {stopped['transaction']}"


def _envelope_rows(trail: dict[str, Any]) -> list[list[str]]:
    """The envelope part the JSON trail's envelope keys make, in the CSV's order."""
    yes = {True: "yes", False: "no"}
    settings = trail["settings"]
    # the nested keys too, so a field added inside one can't be left out of the CSV (#565)
    assert set(settings) == {"time_zone", "confirmations", "accounts"}, settings
    for a in settings["accounts"]:
        assert set(a) == {"id", "kind", "standing_method", "automatic", "issues_1099da"}, a
    for s in trail["stale"]:
        assert set(s) == {"event", "method", "standing_order", "warning"}, s
        # the CSV's row carries its method and standing order only in its warning (a stale choice of an
        # earlier year has no movement row): FIFO's the one method, and the warning names the order
        assert s["method"] == "fifo", s
        assert ("the account's FIFO standing order" in s["warning"]) is s["standing_order"], s
    for w in trail["opening_late"]:
        assert set(w) == {"event", "recorded_at", "deadline", "first"}, w
    rows = [
        ["tax_year", str(trail["tax_year"])],
        ["app_version", trail["app_version"]],
        ["ruleset", trail["ruleset"]],
        ["input_hash", trail["input_hash"]],
        ["input_hash_format", str(trail["input_hash_format"])],
        ["time_zone", settings["time_zone"]],
        ["confirmations", str(settings["confirmations"])],
    ]
    rows += [
        [
            f"account {a['id']}",
            f"kind={a['kind']}; standing_method={a['standing_method'] or 'none'};"
            f" automatic={yes[a['automatic']]}; issues_1099da={yes[a['issues_1099da']]}",
        ]
        for a in settings["accounts"]
    ]
    rows += [["position", p] for p in trail["positions"]]
    rows += [["stale_choice", f"event {s['event']}: {s['warning']}"] for s in trail["stale"]]
    if trail["replay_stopped"] is not None:
        rows.append(["late_choice_replay_stopped_at", _stopped_at(trail["replay_stopped"])])
    rows += [["late_choice", f"event {late['event']}"] for late in trail["late"]]
    for w in trail["opening_late"]:
        first = "the 2025 return's due date" if w["first"] is None else _stopped_at(w["first"])
        rows.append(
            [
                "opening_late",
                f"event {w['event']}: recorded {w['recorded_at']}, deadline {w['deadline']} ({first})",
            ]
        )
    rows += [["automatic_unused_choice", f"event {i}"] for i in trail["automatic"]]
    rows += [["unsupported", u] for u in trail["unsupported"]]
    return rows


def _same_list(items: list[dict[str, Any]], part: list[list[str]], columns: dict[str, str]) -> None:
    """A JSON list's items are a CSV part's rows, in order, each value in the column the map names
    (an unnamed key fails), and nothing else in that part."""
    header, *values = part
    rows = [dict(zip(header, v, strict=True)) for v in values]
    assert len(rows) == len(items), (items, rows)
    for item, row in zip(items, rows, strict=True):
        assert {columns[k]: _cell(k, v) for k, v in item.items()} == row, (item, row)


def _cell(key: str, value: Any) -> str:
    """A JSON trail's value as the CSV writes it."""
    if key == "late":  # the movement's late warning: the `late` part has its figures
        return "yes" if value is not None else "no"
    if key == "long_term":
        return "long" if value else "short"
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):  # a choice's picks, or a fee carry's lots
        return ";".join(f"{v['lot']}:{v['sats']}" if isinstance(v, dict) else str(v) for v in value)
    return str(value)


def _same_part(columns: dict[str, str], part: dict[str, Any], row: dict[str, str]) -> None:
    for key, value in part.items():
        if key == "unknown_basis":  # shown as an empty basis
            assert row["basis"] == "" if value else row["basis"] != "", (part, row)
        elif not (key == "basis" and part.get("unknown_basis")):
            assert row[columns[key]] == _cell(key, value), (key, part, row)
    # and a part's columns the JSON doesn't show for it are empty, but for its event's (shared with the
    # movement's) and an allocated lot's `loss_from`, which the engine's lot takes from its received date
    shown = {columns[key] for key in part} | {"event", "late_event"}
    if row.get("part") == "allocated":
        shown.add("loss_from")
    for column in set(columns.values()) - shown:
        assert row.get(column, "") == "", (column, part, row)


def _every_json_field_has_a_column(trail: dict[str, Any], parts: list[list[list[str]]]) -> None:
    """Each value of the JSON trail's movements (with their parts) and late warnings is in the CSV's
    lot parts or its `late` part, in the column the maps above name. The CSV writes a movement's
    rows in the JSON's order, a part's in its lists' order, so the two are walked side by side."""
    header, *values = parts[0]
    rows = iter([dict(zip(header, v, strict=True)) for v in values])
    for m in trail["movements"]:
        lists = [
            m[k] for k in ("allocations", "gifts", "moves", "created", "replaced", "lots", "draws") if k in m
        ]
        own = [part for listed in lists for part in listed] or [None]
        for part in own:
            row = next(rows)
            for key, value in m.items():
                if key in _PART_LISTS:
                    continue
                if key == "basis" and part is not None:
                    continue  # a part's row has the part's basis: only a row with no part is the event's lot
                assert row[_MOVEMENT_COLUMNS[key]] == _cell(key, value), (key, m, row)
            # and the event's columns the JSON doesn't show for it are empty: nothing CSV-only
            shown = {_MOVEMENT_COLUMNS[key] for key in m if key not in _PART_LISTS}
            for column in set(_MOVEMENT_COLUMNS.values()) - shown - {"basis"}:  # basis: a part's too
                assert row[column] == "", (column, m, row)
            if part is not None:
                _same_part(_PART_COLUMNS, part, row)
    assert next(rows, None) is None  # no CSV row the JSON doesn't show
    late_header, *late_values = parts[4]
    late_rows = iter([dict(zip(late_header, v, strict=True)) for v in late_values])
    for warning in trail["late"]:
        keys = [key for key in warning if key != "standing"]
        assert {_LATE_COLUMNS[key] for key in keys} <= set(late_header)  # a key not named fails here
        for part in warning["standing"]:
            row = next(late_rows)
            for key in keys:
                assert row[_LATE_COLUMNS[key]] == _cell(key, warning[key]), (key, warning, row)
            _same_part(_STANDING_COLUMNS, part, row)
    assert next(late_rows, None) is None
    assert set(trail) == _TRAIL_KEYS, set(trail) ^ _TRAIL_KEYS  # a new top-level key fails here
    _same_list(trail["opening_differs"], parts[1], _DIFFERS_COLUMNS)
    _same_list(trail["pool"], parts[2], _POOL_COLUMNS)
    assert parts[3] == [["not_recorded"], *([line] for line in trail["not_recorded"])]
    assert parts[5] == [["field", "value"], *_envelope_rows(trail)]  # every row, in order
    assert len(parts) == 6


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
    "lot_basis",
    "lot_loss_basis",
    "inherited",
    "bought",
    "carried_fee",
    "carried_from",
    "always_long",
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
    reply = w.trail_csv()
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
    # the event's own moment and total, fee included, as the JSON trail shows them (#446)
    assert (moved["event_at"], moved["event_sats"], moved["event_proceeds"]) == (
        "2025-02-01T12:00:00+00:00",
        "1001",
        "",
    )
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
    # the sale's moment as the engine ran it, and its own sats and proceeds (#446)
    assert (sold["event_at"], sold["event_sats"], sold["event_proceeds"]) == (
        "2025-03-01T12:00:00+00:00",
        "500",
        "30.00",
    )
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
            "",
            "",
            "no",
            "no",
            "0",
            "",
            "",
        ],
    ]
    assert ["late_choice", f"event {sale}"] in envelope
    shown = w.get("/api/reports/audit-trail?year=2025").json()
    standing = shown["late"][0]["standing"][0]
    assert standing["basis"] == "5.50"  # the CSV's figures are the JSON's
    _same_allocation(dict(zip(late[0], late[1], strict=True)), standing)
    form = w.post("/api/exports/8949/download", {"year": "2025"})
    rows_8949, _, late_8949, _ = _parts(form.body.decode("utf-8"))
    row = dict(zip(rows_8949[0], rows_8949[1], strict=True))
    assert (row["event"], row["late_choice"], row["late_replayed"]) == (str(sale), "yes", "yes")
    assert late_8949 == late  # every report carries every late warning


def test_the_audit_trail_csv_carries_a_gifts_parts_and_its_late_standing_lots_446(w: Exporting) -> None:
    """A gift given of a bought lot, chosen late, against the inherited lot the standing method takes:
    the gift's part and the late part's standing gift carry the JSON's figures, each lot's
    always-long flag among them (`trail_csv` compares every value)."""
    exchange = ac.add_entity(w.db, "Another exchange", "exchange")
    x = ac.add_tax_account(w.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    inherited = w.add("inherit", x, "2025-01-02T12:00:00Z", 1_000, usd="40.00")
    later = w.add("buy", x, "2025-02-02T12:00:00Z", 1_000, usd="20.00")
    gift = w.add("gift_out", x, "2025-03-02T12:00:00Z", 1_000, usd="0.00")
    w.identify(gift, (later, 1_000))  # now: late, and not the standing method's
    reply = w.trail_csv()
    assert reply.status == 200, reply.body
    parts = _parts(reply.body.decode("utf-8"))
    rows = [dict(zip(parts[0][0], v, strict=True)) for v in parts[0][1:]]
    given = next(r for r in rows if r["part"] == "gift")
    assert (given["event"], given["lot"], given["always_long"], given["late_choice"]) == (
        str(gift),
        str(later),
        "no",
        "yes",
    )
    (standing,) = [dict(zip(parts[4][0], v, strict=True)) for v in parts[4][1:]]
    assert (standing["standing_part"], standing["lot"], standing["always_long"], standing["basis"]) == (
        "gift",
        str(inherited),
        "yes",
        "40.00",
    )


def test_the_audit_trail_csv_lists_a_wallets_lots_on_no_coin_adr0041(w: Exporting) -> None:
    """A wallet buy linked to no coin stays in the pool: the CSV's pool part lists it as the JSON
    trail's `pool` does (`trail_csv` compares the two, #563)."""
    unlinked = w.add("buy", w.wallet, "2025-01-02T12:00:00Z", 700, usd="7.00")
    pooled = w.get("/api/reports/audit-trail?year=2025").json()["pool"]
    assert pooled == [{"account": w.wallet, "lot": str(unlinked), "sats": 700}]  # the scenario
    reply = w.trail_csv()
    assert reply.status == 200, reply.body
    pool = _parts(reply.body.decode("utf-8"))[2]
    assert pool == [["pool_account", "pool_lot", "sats"], [str(w.wallet), str(unlinked), "700"]]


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
    reply = w.trail_csv()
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


def test_the_audit_trail_csv_carries_a_stale_choice_and_a_stopped_replay_565(w: Exporting) -> None:
    """A stale choice and a replay that stops at a wallet spend: the trail CSV's envelope carries both, as
    the JSON trail does (`trail_csv` compares them row by row, #565)."""
    exchange = ac.add_entity(w.db, "Another exchange", "exchange")
    x = ac.add_tax_account(w.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    # a stale choice: an earlier sale with no choice sold all of `a` by FIFO (#385)
    a = w.add("buy", x, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    w.add("buy", x, "2024-02-02T12:00:00Z", 1_000, usd="20.00")
    w.add("sell", x, "2024-03-02T12:00:00Z", 1_000, usd="15.00")
    stale = w.add("sell", x, "2025-03-01T12:00:00Z", 500, usd="30.00")
    w.identify(stale, (a, 500))
    # and one of an earlier year, on an account with a FIFO standing order: no 2025 movement shows it
    ordered = ac.add_tax_account(
        w.db, "Ordered exchange", "custodial", entity_id=exchange, standing_method="fifo", automatic=False
    )
    c = w.add("buy", ordered, "2023-01-02T12:00:00Z", 1_000, usd="10.00")
    w.add("buy", ordered, "2023-02-02T12:00:00Z", 1_000, usd="20.00")
    w.add("sell", ordered, "2023-03-02T12:00:00Z", 1_000, usd="15.00")
    earlier = w.add("sell", ordered, "2024-03-01T12:00:00Z", 500, usd="30.00")
    w.identify(earlier, (c, 500))
    # a late choice the replay can't follow: the withdrawal's coin is spent from the wallet
    y = ac.add_tax_account(w.db, "Second manual exchange", "custodial", entity_id=exchange, automatic=False)
    w.add("buy", y, "2023-12-31T12:00:00Z", 500, usd="1.00")
    newer = w.add("buy", y, "2024-01-01T12:00:00Z", 1_000, usd="4.00")
    out = w.add("withdrawal", y, "2024-01-02T12:00:00Z", 1_000, to=w.wallet)
    coin = w.coin(out, "2024-01-02T12:00:00+00:00", 1_000)
    w.identify(out, (newer, 1_000))  # made now: late
    # to two identical outputs: it traces in the real run, but the replay can't split the coin's lots
    halves = [TxOut(500, STRANGER, KEYHASH), TxOut(500, STRANGER, KEYHASH)]
    sent = w._tx("2025-03-05T12:00:00+00:00", [coin], halves).txid
    spend = w.add("spend", w.wallet, "2025-03-05T12:00:00Z", 1_000, usd="30.00", txid=sent)
    trail = w.get("/api/reports/audit-trail?year=2025").json()
    stales = [(s["event"], s["standing_order"]) for s in trail["stale"]]
    assert (trail["replay_stopped"], sorted(stales)) == (spend, sorted([(stale, False), (earlier, True)]))
    reply = w.trail_csv()
    assert reply.status == 200, reply.body
    envelope = _parts(reply.body.decode("utf-8"))[-1]
    stale_rows = sorted(v.split(":")[0] for f, v in envelope[1:] if f == "stale_choice")
    assert stale_rows == sorted([f"event {stale}", f"event {earlier}"])
    assert [v for f, v in envelope[1:] if f == "late_choice_replay_stopped_at"] == [f"event {spend}"]


def test_the_audit_trail_csv_carries_a_differing_gift_with_a_loss_basis_565(w: Exporting) -> None:
    """An allocated gift lot with a loss basis differs from the buy it replaced: its differing row carries
    when the gift was received (`loss_from`) and its loss basis, as the JSON trail does (#565)."""
    w.add("buy", w.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    lots = [
        {
            "sats": 1_000,
            "basis": "10.00",
            "acquired": "2022-06-01",
            "received": "2023-01-01",
            "loss_basis": "5.00",
        }
    ]
    body = {"usd": "10.00", "method": "by account", "lots": lots}
    w.add("opening_allocation_2025", w.exchange, "2025-01-03T12:00:00Z", 1_000, **body)
    trail = w.get("/api/reports/audit-trail?year=2025").json()
    assert "blocked" not in trail, trail
    (gift,) = [d for d in trail["opening_differs"] if d["loss_from"] is not None]  # the scenario
    assert (gift["loss_from"], gift["allocated_loss_basis"]) == ("2023-01-01", "5.00")
    reply = w.trail_csv()
    assert reply.status == 200, reply.body
    differs = _parts(reply.body.decode("utf-8"))[1]
    table = [dict(zip(differs[0], r, strict=True)) for r in differs[1:]]
    assert [(r["loss_from"], r["allocated_loss_basis"]) for r in table if r["loss_from"]] == [
        ("2023-01-01", "5.00")
    ]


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
    # the audit trail's too, compared row by row with its JSON (#565)
    trail = w.trail_csv()
    assert trail.status == 200, trail.body
    *_, envelope = _parts(trail.body.decode("utf-8"))
    assert [v for k, v in envelope[1:] if k == "automatic_unused_choice"] == [f"event {sale}"]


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
    reply = w.trail_csv()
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
    reply = w.trail_csv()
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


def test_the_audit_trail_csv_carries_a_late_and_differing_opening_allocation_t508(w: Exporting) -> None:
    """The warnings the JSON trail shows: a late allocation in the envelope, with when it was recorded on
    its row, and the dates whose sats and basis differ from those replaced; a gift without a loss basis
    has no `loss_from`, as the engine's lot."""
    w.add("buy", w.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    sale = w.add("sell", w.exchange, "2025-03-01T12:00:00Z", 400, usd="30.00")
    lots = [{"sats": 1_000, "basis": "10.00", "acquired": "2022-06-01", "received": "2023-01-01"}]
    body = {"usd": "10.00", "method": "by account", "lots": lots}
    opening = w.add("opening_allocation_2025", w.exchange, "2025-03-02T12:00:00Z", 1_000, **body)
    reply = w.trail_csv()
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
    # every report's CSV envelope carries it, as its JSON does (T-508, #556)
    reports = (("8949", "2025"), ("income", "2025"), ("summary", "2025"), ("holdings", "2025-12-31"))
    for which, param in reports:
        body = {"as_of": param} if which == "holdings" else {"year": param}
        reply = w.post(f"/api/exports/{which}/download", body)
        assert reply.status == 200, (which, reply.body)
        envelope = _parts(reply.body.decode("utf-8"))[-1]
        assert [v for f, v in (tuple(r) for r in envelope[1:]) if f == "opening_late"] == [late], which
