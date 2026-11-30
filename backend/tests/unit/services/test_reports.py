"""The reports over the ledger's run (PLAN §8, M7; ADR 0011, ADR 0044): the sale facts each disposal's
account gives, the stale warnings, and refusals. Synthetic data only."""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from coinacct.services import reports as service
from coinacct.services.imports import ImportRefused
from coinacct.services.ledger import Ledger, run_upto
from coinacct.services.reports import Reports, Sale, Stale, sales
from coinacct.storage import accounts as ac
from coinacct.storage import events as ev
from coinacct.storage import tracing
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.tax import engine
from coinacct.tax import reports as builders

AT = "2026-10-14T12:00:00+00:00"
D = Decimal


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Ledger]]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    conn = open_db(data)
    record_chain(conn, "regtest")
    yield conn, Ledger(functools.partial(open_reader, data))
    conn.close()


def _sale(conn: sqlite3.Connection, account: int, year: int, kind: ev.EventKind = "sell") -> int:
    ev.add_event(conn, ev.Event("buy", account, datetime(year, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT)
    return ev.add_event(
        conn, ev.Event(kind, account, datetime(year, 6, 1, tzinfo=UTC), 1_000, D("20.00")), at=AT
    )


@pytest.mark.parametrize(
    ("kind", "issues_1099da", "disposal", "year", "expected"),
    [
        ("self_custody", False, "sell", 2025, Sale("onchain", reported=False)),  # I/L
        ("self_custody", False, "spend", 2024, Sale("onchain", reported=False)),  # C/F
        # ADR 0011: an exchange sale is H/K by default from 2025, whatever the flag says
        ("custodial", True, "sell", 2025, Sale("exchange", reported=True)),
        ("custodial", False, "sell", 2025, Sale("exchange", reported=True)),
        ("custodial", True, "sell", 2024, Sale("exchange", reported=False)),  # no 1099-DA before 2025: C/F
        # ADR 0043: a spend sent straight from an exchange is on-chain: I/L unless a 1099-DA reports it
        ("custodial", True, "spend", 2025, Sale("onchain", reported=True)),  # H/K
        ("custodial", False, "spend", 2025, Sale("onchain", reported=False)),  # I/L
        ("custodial", True, "spend", 2024, Sale("onchain", reported=False)),  # C/F
    ],
)
def test_a_disposals_sale_facts_come_from_its_account_t510(  # noqa: PLR0913, PLR0917 - the parametrized facts
    db: tuple[sqlite3.Connection, Ledger],
    kind: ac.AccountKind,
    issues_1099da: bool,
    disposal: ev.EventKind,
    year: int,
    expected: Sale,
) -> None:
    conn, ledger = db
    entity = ac.add_entity(conn, "Some exchange", "exchange") if kind == "custodial" else None
    account = ac.add_tax_account(conn, "Account", kind, entity_id=entity, issues_1099da=issues_1099da)
    sale = _sale(conn, account, year, disposal)
    run = ledger.run()
    assert sales(run, year) == {str(sale): expected}
    assert sales(run, year + 1) == {}  # only the tax year's disposals


def test_the_stale_warning_names_the_method_used_t508() -> None:
    assert Stale(4, standing_order=False).warning.endswith(": FIFO was used instead")
    assert Stale(4, standing_order=True).warning.endswith(
        ": the account's FIFO standing order was used instead"
    )
    assert Stale(4, standing_order=True).method == "fifo"


@pytest.mark.parametrize("year", [2012, 2027, True, "2025"])
def test_a_year_without_a_rule_set_is_refused(db: tuple[sqlite3.Connection, Ledger], year: object) -> None:
    reports = Reports(db[1])
    for build in (reports.form_8949, reports.income, reports.summary):
        with pytest.raises(ImportRefused, match=r"^a tax year is a whole number from 2013 to 2026$"):
            build(year)  # type: ignore[arg-type]


def test_holdings_are_as_of_a_date(db: tuple[sqlite3.Connection, Ledger]) -> None:
    with pytest.raises(ImportRefused, match=r"^holdings are as of a date$"):
        Reports(db[1]).holdings(datetime(2025, 1, 1, tzinfo=UTC))  # a datetime is a date, but not a tax date


def test_a_builders_refusal_names_only_the_event_t403(
    db: tuple[sqlite3.Connection, Ledger], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> object:
        raise engine.EngineError("disposal '5': lot 'Cold wallet secret label' can't be used")

    monkeypatch.setattr(builders, "form_8949", refuse)
    with pytest.raises(ImportRefused) as e:
        Reports(db[1]).form_8949(2025)
    assert str(e.value) == "the lot engine can't use event 5 as stored: check it, its accounts and its lots"


def test_the_prefix_run_takes_the_same_methods_and_a_refusal_is_fixed_t403(
    db: tuple[sqlite3.Connection, Ledger], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody", standing_method="fifo")
    sale = _sale(conn, wallet, 2025)
    run = ledger.run()
    upto = run_upto(run, date(2025, 5, 31))
    assert [e.id for e in upto.events] == [e.id for e in run.inputs if e.id != str(sale)]
    assert run_upto(run, date(2025, 6, 1)).allocations == run.result.allocations

    def refuse(*args: object, **kwargs: object) -> engine.Result:
        raise engine.EngineError("lot 'secret' can't be used")

    monkeypatch.setattr(engine, "run", refuse)
    with pytest.raises(ImportRefused, match=r"^the lot engine can't use the stored events"):
        run_upto(run, date(2025, 5, 31))


def test_a_reorged_events_block_is_listed_with_the_engines(db: tuple[sqlite3.Connection, Ledger]) -> None:
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    tracing.set_tracking_start(conn, wallet, datetime(2020, 1, 1, tzinfo=UTC), at=AT)  # else it blocks
    txid = "ef" * 32
    bought = ev.add_event(
        conn, ev.Event("buy", wallet, datetime(2025, 1, 2, tzinfo=UTC), 1_000, D("10.00"), txid=txid), at=AT
    )
    conn.execute("INSERT INTO review_queue (txid) VALUES (?)", (txid,))
    assert ledger.run().reorged == (bought,)
    out = Reports(ledger).summary(2025)
    assert out.report == service.Blocked((service.Reorged(bought),))
    assert (out.stale, out.automatic) == ((), ())
