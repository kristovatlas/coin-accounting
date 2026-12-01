"""The CSV export's `late` part (services/exports.py; ADR 0008 §4, ADR 0040; T-503)."""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime
from decimal import Decimal as D
from types import SimpleNamespace

from coinacct.services import exports
from coinacct.tax import engine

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
        "8", AT, (engine.GiftGiven("8", "2", 10, D("0.10"), date(2024, 2, 2), False, True),), replayed=False
    )
    unknown = engine.LateIdentification(
        "9", AT, (engine.GiftGiven("9", "3", 10, D("0"), date(2024, 2, 2), True),)
    )
    moved = engine.LateIdentification(
        "10", AT, (engine.Moved("10", "1", "1@10", "4", 20, D("0.20"), date(2024, 1, 2), 1, ("5", "6")),)
    )
    # an inherited gift lot sold, with each of its Form 8949 inputs and a fee carry set, so no column
    # can stand in for another
    donated = engine.LateIdentification(
        "11",
        AT,
        (
            engine.Allocation(
                "11",
                "5",
                30,
                D("6.00"),
                D("2.00"),
                date(2023, 5, 6),
                date(2025, 4, 1),
                True,
                rule="donor",
                lot_basis=D("7.00"),
                lot_loss_basis=D("4.00"),
                inherited=True,
                bought=False,
                carried_fee=2,
                carried_from=("x", "y"),
            ),
            # and a lot bought in the sale's own account
            engine.Allocation(
                "11", "6", 10, D("1.00"), D("0.50"), date(2025, 1, 6), date(2025, 4, 1), False, bought=True
            ),
        ),
    )
    header, *rows = _rows((sold, given, unknown, moved, donated))
    assert header[:4] == ["late_event", "identified_at", "replayed", "standing_part"]
    assert header[-7:] == [
        "lot_basis",
        "lot_loss_basis",
        "inherited",
        "bought",
        "carried_fee",
        "carried_from",
        "always_long",
    ]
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
            *("", "", "no", "no", "0", "", ""),  # its lot bases, Form 8949 inputs and fee carry (#446)
        ],
        # an inherited lot given: always long-term
        ["8", AT.isoformat(), "no", "gift", "2", "", "10", "0.10", "2024-02-02", *([""] * 11), "yes"],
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
            *("", "", "", "", "", "", "no"),
        ],  # basis unknown
        # a moved part carrying a fee's basis (ADR 0043)
        [
            *("10", AT.isoformat(), "yes", "moved", "1", "1@10", "20", "0.20", "2024-01-02", "", "4"),
            *([""] * 7),
            *("1", "5;6", ""),
        ],
        [
            *("11", AT.isoformat(), "yes", "allocation", "5", "", "30", "6.00", "2023-05-06", "2.00", ""),
            *("2025-04-01", "long", "donor", "7.00", "4.00", "yes", "no", "2", "x;y", ""),
        ],
        [
            *("11", AT.isoformat(), "yes", "allocation", "6", "", "10", "1.00", "2025-01-06", "0.50", ""),
            *("2025-04-01", "short", "cost", "", "", "no", "yes", "0", "", ""),
        ],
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
