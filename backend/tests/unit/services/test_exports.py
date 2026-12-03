"""The CSV export's `late` part (services/exports.py; ADR 0008 §4, ADR 0040; T-503)."""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime
from decimal import Decimal as D
from types import SimpleNamespace

from coinacct.services import exports
from coinacct.tax import engine, reports

AT = datetime(2025, 3, 2, 12, 0, tzinfo=UTC)


def _rows(late: tuple[engine.LateIdentification, ...]) -> list[list[str]]:
    rendered = exports._late(SimpleNamespace(late=late))
    return list(csv.reader(io.StringIO(rendered.text)))


def test_each_kind_of_standing_part_and_whether_it_was_replayed_adr0040() -> None:
    """A sale's standing allocations, a gift's records and a transfer's moved parts each name their
    kind; a choice judged after the replay stopped says so (`replayed`: no)."""
    sold = engine.LateIdentification(
        "7",
        AT,
        (engine.Allocation("7", "1", 500, D("5.50"), D("30.00"), date(2024, 1, 2), date(2025, 3, 1), True),),
    )
    given = engine.LateIdentification(
        "8", AT, (engine.GiftGiven("8", "2", 10, D("0.10"), date(2024, 2, 2), False),), replayed=False
    )
    unknown = engine.LateIdentification(
        "9", AT, (engine.GiftGiven("9", "3", 10, D("0"), date(2024, 2, 2), True),)
    )
    moved = engine.LateIdentification(
        "10", AT, (engine.Moved("10", "1", "1@10", "4", 20, D("0.20"), date(2024, 1, 2)),)
    )
    header, *rows = _rows((sold, given, unknown, moved))
    assert header[:4] == ["late_event", "identified_at", "replayed", "standing_part"]
    assert rows == [
        [
            "7",
            AT.isoformat(),
            "yes",
            "allocation",
            "1",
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
        ["8", AT.isoformat(), "no", "gift", "2", "", "10", "0.10", "2024-02-02", "", "", "", "", ""],
        [
            "9",
            AT.isoformat(),
            "yes",
            "gift",
            "3",
            "",
            "10",
            "",
            "2024-02-02",
            "",
            "",
            "",
            "",
            "",
        ],  # basis unknown
        ["10", AT.isoformat(), "yes", "moved", "1", "1@10", "20", "0.20", "2024-01-02", "", "4", "", "", ""],
    ]


def test_a_replay_stopped_at_a_received_coin_names_its_outpoint_not_an_event_adr0041() -> None:
    """The JSON report names it by its outpoint; the CSV envelope does too, never `event rx...`."""
    coin = f"{'ab' * 32}:1"
    assert exports._stopped_at(f"rx{coin}") == f"received coin {coin}"
    assert exports._stopped_at("12") == "event 12"
    assert exports._stopped_at(f"cx{'ab' * 32}") == f"transaction {'ab' * 32}"


def test_a_trail_row_shows_the_block_time_beside_the_users_override_adr0046() -> None:
    """ADR 0046 §6: the CSV trail shows a chain event's block time and the override that set its tax
    date; an off-chain event has neither."""
    from coinacct.tax.reports import Movement  # noqa: PLC0415 - this test only

    block, override = AT, AT.replace(hour=10)
    coin = engine.Received(
        "r", "1", date(2025, 3, 2), block, "ab" * 32 + ":0", 1_000, engine.ChainPlace(9, 1, block, override)
    )
    head = exports._head(Movement(coin, "received"))
    assert (head["block_time"], head["block_time_override"]) == (block.isoformat(), override.isoformat())
    buy = engine.Acquisition("b", "1", date(2025, 3, 2), "buy", 1_000, D("1.00"))
    head = exports._head(Movement(buy, "buy"))
    assert (head["block_time"], head["block_time_override"]) == (None, None)


def test_the_audit_trail_csv_has_a_row_for_each_fee_basis_record_293() -> None:
    """A consolidation's fee sats whose basis joined another lot, and a wallet gift's, whose basis
    isn't recovered, each get a `fee` row: the lot, its sats and basis, and the lot that took it (ADR
    0043)."""
    tx = engine.WalletTx(
        "tx1", "w", date(2025, 3, 1), AT, "t1", (engine.Spent("a:0", 1_000, "w"),), (), None
    )  # fmt: skip
    fees = (
        engine.FeeBasis("tx1", "L1", 100, D("10.00"), D("8.00"), "L2"),
        engine.FeeBasis("g", "L3", 50, D("1.50"), None, None),
        engine.FeeBasis("tx1", "L4", 10, D("0.10"), None, "L4@tx1#0", kept=True),
    )
    trail = reports.AuditTrail(
        2025, (reports.Movement(tx, "wallet_tx", method="coins", txid="t1", fees=fees),)
    )
    header, *rows = list(csv.reader(io.StringIO(exports._rows_audit(trail)[0].text)))
    got = [dict(zip(header, row, strict=True)) for row in rows]
    shown = [(r["part"], r["lot"], r["sats"], r["basis"], r["loss_basis"], r["into"], r["kept"]) for r in got]
    assert shown == [
        ("fee", "L1", "100", "10.00", "8.00", "L2", "no"),
        ("fee", "L3", "50", "1.50", "", "", "no"),
        ("fee", "L4", "10", "0.10", "", "L4@tx1#0", "yes"),  # its own fragment: kept, not joined
    ]
    assert {r["kind"] for r in got} == {"wallet_tx"}
