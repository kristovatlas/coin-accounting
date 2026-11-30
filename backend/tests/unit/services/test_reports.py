"""The reports over the ledger's run (PLAN §8, M7; ADR 0011, ADR 0044; T-503, T-507): the sale facts each
disposal's account gives, the stale warnings, refusals, and the envelope (app version, settings, input
hash, unsupported list). Synthetic data only."""

from __future__ import annotations

import dataclasses
import functools
import sqlite3
import tomllib
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from coinacct.domain.version import APP_VERSION
from coinacct.services import reports as service
from coinacct.services.imports import ImportRefused
from coinacct.services.ledger import Ledger, Run, Unchecked, run_upto
from coinacct.services.reports import Reports, Sale, Stale, sales
from coinacct.storage import accounts as ac
from coinacct.storage import events as ev
from coinacct.storage import tracing
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.storage.settings import set_time_zone
from coinacct.tax import engine
from coinacct.tax import reports as builders
from coinacct.tax.tracing import Output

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


# --- the report envelope (PLAN §8; T-503, T-507) ---------------------------------------------------------

NOON = datetime(2025, 6, 1, 12, tzinfo=UTC)
CHOSEN_AT = datetime(2025, 6, 2, 9, tzinfo=UTC)
WALLET = ac.TaxAccount(1, "Wallet", "self_custody", None, "fifo", False, False)
EXCHANGE = ac.TaxAccount(2, "Exchange", "custodial", 7, None, True, True)


def _inputs() -> list[engine.Event]:
    """A buy in the wallet, a sale there of an identified part of it, and a withdrawal from the exchange
    with the basis the user gave its sats."""
    return [
        engine.Acquisition("1", "1", date(2025, 1, 2), "buy", 1_000, D("10.00")),
        engine.Disposal(
            "2", "1", date(2025, 6, 1), NOON, "sell", 500, D("20.00"), (engine.Pick("1", 500),), CHOSEN_AT
        ),
        engine.Transfer(
            "3",
            "2",
            "1",
            date(2025, 7, 1),
            NOON.replace(month=7),
            "withdrawal",
            300,
            10,
            None,
            None,
            D("3.00"),
            date(2023, 1, 1),
        ),
    ]


def _run(**changes: object) -> Run:
    inputs = changes.pop("inputs", _inputs())
    run = Run(
        inputs,  # type: ignore[arg-type]
        engine.run(_inputs(), {"1": "fifo"}),  # the hash never reads the result
        (),
        (),
        tax_accounts=(WALLET, EXCHANGE),
        chosen={2: ((ev.Choice("1", 500),), CHOSEN_AT)},
        txids={1: "ab" * 32},
        time_zone="America/New_York",
    )
    return dataclasses.replace(run, **changes)  # type: ignore[arg-type]


def _wallet_tx(**changes: object) -> engine.WalletTx:
    """A coin-traced wallet's spend: a synthetic coin of account 1 out to someone else's script."""
    tx = engine.WalletTx(
        "4",
        "1",
        date(2025, 8, 1),
        NOON.replace(month=8),
        "ef" * 32,
        (engine.Spent("cd" * 32 + ":0", 1_000, "1"),),
        (Output(0, 990, bytes.fromhex("0014" + "33" * 20), event="5"),),
        engine.Disposal("5", "1", date(2025, 8, 1), NOON.replace(month=8), "spend", 990, D("9.90")),
    )
    return dataclasses.replace(tx, **changes)  # type: ignore[arg-type]


def _event(i: int, **changes: object) -> list[engine.Event]:
    inputs = _inputs()
    inputs[i] = dataclasses.replace(inputs[i], **changes)  # type: ignore[arg-type]
    return inputs


# Pinned: the same input gives this digest in every process, on every machine. A change to what the hash
# covers or how it is serialized changes it: bump `_HASH_FORMAT` and pin the new digest.
PINNED = "0c5580f0373c1366060ad1c6d478e6a4873d0c3c6adef955a23c13070c98da7d"


def test_the_input_hash_is_stable_across_runs_t503() -> None:
    assert service.input_hash(_run()) == service.input_hash(_run()) == PINNED
    # the order a mapping was built in doesn't matter: the hash sorts it
    chosen = {3: ((ev.Choice("1", 1),), CHOSEN_AT), 2: ((ev.Choice("1", 500),), CHOSEN_AT)}
    txids = {3: "cd" * 32, 1: "ab" * 32}
    assert service.input_hash(_run(chosen=chosen, txids=txids)) == service.input_hash(
        _run(chosen=dict(sorted(chosen.items())), txids=dict(sorted(txids.items())))
    )
    # a moment is taken in UTC, whatever offset it was given in
    eastern = NOON.astimezone(ZoneInfo("America/New_York"))
    assert service.input_hash(_run(inputs=_event(1, at=eastern))) == service.input_hash(_run())


@pytest.mark.parametrize(
    "changed",
    [
        # the engine's input: each field of each kind of event, and the events' order
        pytest.param({"inputs": _event(0, sats=1_001)}, id="sats"),
        pytest.param({"inputs": _event(0, basis=D("10.01"))}, id="basis"),
        pytest.param({"inputs": _event(0, basis=None)}, id="unknown-basis"),
        pytest.param({"inputs": _event(0, kind="income")}, id="acquisition-kind"),
        pytest.param({"inputs": _event(0, on=date(2025, 1, 3))}, id="tax-date"),
        pytest.param({"inputs": _event(0, account="2")}, id="account"),
        pytest.param({"inputs": _event(1, proceeds=D("20.01"))}, id="proceeds"),
        pytest.param({"inputs": _event(1, at=NOON.replace(minute=1))}, id="moment"),
        pytest.param({"inputs": _event(1, kind="spend")}, id="disposal-kind"),
        pytest.param({"inputs": _event(1, picks=(engine.Pick("1", 499),))}, id="picks"),
        pytest.param({"inputs": _event(1, picks=None, identified_at=None)}, id="standing-method"),
        pytest.param({"inputs": _event(1, identified_at=CHOSEN_AT.replace(hour=10))}, id="identified-at"),
        pytest.param({"inputs": _event(2, fee_sats=11)}, id="fee"),
        pytest.param({"inputs": _event(2, to="3")}, id="destination"),
        pytest.param({"inputs": _event(2, missing_basis=D("3.01"))}, id="missing-basis"),
        pytest.param({"inputs": _event(2, missing_acquired=date(2023, 1, 2))}, id="missing-acquired"),
        pytest.param({"inputs": _event(0, id="9")}, id="event-id"),
        pytest.param({"inputs": _inputs()[:2]}, id="event-removed"),
        pytest.param({"inputs": [_inputs()[i] for i in (0, 2, 1)]}, id="order"),
        # the tax-affecting settings, and so the standing methods
        pytest.param({"time_zone": "UTC"}, id="time-zone"),
        pytest.param({"confirmations": 1}, id="confirmations"),
        pytest.param(
            {"tax_accounts": (dataclasses.replace(WALLET, standing_method=None), EXCHANGE)},
            id="order-of-lots",
        ),
        pytest.param(
            {"tax_accounts": (dataclasses.replace(WALLET, automatic=True), EXCHANGE)}, id="automatic"
        ),
        pytest.param(
            {"tax_accounts": (WALLET, dataclasses.replace(EXCHANGE, issues_1099da=False))}, id="1099-da"
        ),
        pytest.param(
            {"tax_accounts": (WALLET, dataclasses.replace(EXCHANGE, kind="self_custody"))}, id="kind"
        ),
        pytest.param({"tax_accounts": (WALLET,)}, id="account-removed"),
        # the stored choices (a stale one's too), the txids and the review queue
        pytest.param({"chosen": {2: ((ev.Choice("1", 400),), CHOSEN_AT)}}, id="stored-choice"),
        pytest.param({"chosen": {2: ((ev.Choice("1", 500),), NOON)}}, id="stored-choice-time"),
        pytest.param({"chosen": {}}, id="no-stored-choice"),
        pytest.param({"txids": {1: "ac" * 32}}, id="txid"),
        pytest.param({"txids": {1: "ab" * 32, 2: "cd" * 32}}, id="txid-added"),
        pytest.param({"reorged": (1,)}, id="reorged"),
        # what the ledger's own chain checks block: the same engine input, blocked or not (T-207)
        pytest.param({"unchecked": (Unchecked(2, "unconfirmed"),)}, id="unconfirmed"),
        pytest.param({"unchecked": (Unchecked(2, "bad_link"),)}, id="bad-link"),
        # coin tracing's input (ADR 0041): a wallet transaction's chain data, and tracking starts
        pytest.param({"inputs": [*_inputs(), _wallet_tx()]}, id="wallet-tx"),
        pytest.param({"wallets": {"1": engine.Wallet(NOON)}}, id="tracking-start"),
        pytest.param({"wallets": {"1": engine.Wallet(None)}}, id="tracking-start-unset"),
    ],
)
def test_the_input_hash_changes_when_any_input_changes_t503(changed: dict[str, object]) -> None:
    assert service.input_hash(_run(**changed)) != service.input_hash(_run())


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param({"txid": "ee" * 32}, id="txid"),
        pytest.param({"inputs": (engine.Spent("cd" * 32 + ":1", 1_000, "1"),)}, id="input-outpoint"),
        pytest.param({"inputs": (engine.Spent("cd" * 32 + ":0", 1_000, None),)}, id="input-owner"),
        pytest.param(
            {"outputs": (Output(0, 990, bytes.fromhex("0014" + "44" * 20), event="5"),)}, id="output-script"
        ),
        pytest.param({"outputs": (Output(0, 990, bytes.fromhex("0014" + "33" * 20)),)}, id="output-event"),
    ],
)
def test_the_input_hash_covers_a_wallet_transactions_chain_data_adr0041(changed: dict[str, object]) -> None:
    base = service.input_hash(_run(inputs=[*_inputs(), _wallet_tx()]))
    assert service.input_hash(_run(inputs=[*_inputs(), _wallet_tx(**changed)])) != base


def test_the_input_hash_covers_each_wallets_tracking_start_adr0041() -> None:
    """The coins received before a wallet's tracking start draw from its pool; after it, they block."""
    hashes = {
        service.input_hash(_run(wallets=wallets))
        for wallets in (
            {"1": engine.Wallet(NOON)},
            {"1": engine.Wallet(NOON.replace(day=2))},
            {"1": engine.Wallet(None)},
            {"3": engine.Wallet(NOON)},
            {"1": engine.Wallet(NOON), "3": engine.Wallet(NOON)},
        )
    }
    assert len(hashes) == 5


def test_the_input_hash_leaves_out_what_isnt_tax_input() -> None:
    """An account's name and entity aren't tax treatment, and the run's derived lists (stale, automatic)
    follow from what the hash does cover."""
    renamed = (dataclasses.replace(WALLET, name="Renamed"), dataclasses.replace(EXCHANGE, entity_id=8))
    base = service.input_hash(_run())
    assert service.input_hash(_run(tax_accounts=renamed)) == base
    assert service.input_hash(_run(stale=(2,), automatic=(2,))) == base


@pytest.mark.parametrize(
    ("inputs", "match"),
    [
        (_event(0, basis=10.0), "can't take a float"),  # architecture §2: no floats in tax figures
        (_event(1, at=NOON.replace(tzinfo=None)), "timezone-aware moments only"),
    ],
)
def test_the_input_hash_refuses_a_value_it_cant_serialize_one_way(inputs: object, match: str) -> None:
    with pytest.raises(TypeError, match=match):
        service.input_hash(_run(inputs=inputs))


def test_every_report_carries_the_envelope_from_its_run_t507(db: tuple[sqlite3.Connection, Ledger]) -> None:
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody", standing_method="fifo", automatic=False)
    entity = ac.add_entity(conn, "Some exchange", "exchange")
    exchange = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=entity, issues_1099da=True)
    _sale(conn, wallet, 2025)
    set_time_zone(conn, "Europe/Amsterdam")
    reports = Reports(ledger)
    run = ledger.run()
    assert run.time_zone == "Europe/Amsterdam"
    expected = service.Settings(
        "Europe/Amsterdam",
        6,
        (
            service.AccountSettings(wallet, "self_custody", "fifo", False, False),
            service.AccountSettings(exchange, "custodial", None, True, True),
        ),
    )
    for out in (
        reports.form_8949(2025),
        reports.income(2025),
        reports.summary(2025),
        reports.holdings(date(2025, 12, 31)),
        reports.audit_trail(2025),
    ):
        assert (out.app_version, out.settings, out.unsupported) == (
            APP_VERSION,
            expected,
            service.UNSUPPORTED,
        )
        assert out.input_hash == service.input_hash(run)
    set_time_zone(conn, "UTC")
    assert reports.summary(2025).input_hash != service.input_hash(run)


def test_the_input_hash_holds_no_path_t503(tmp_path: Path) -> None:
    """The same stored data in two data directories hashes the same: no path enters the hash."""
    hashes = []
    for name in ("one", "two"):
        d = tmp_path / name
        d.mkdir(mode=0o700)
        data = open_data_dir(str(d))
        conn = open_db(data)
        record_chain(conn, "regtest")
        _sale(conn, ac.add_tax_account(conn, "Wallet", "self_custody"), 2025)
        conn.close()
        hashes.append(Reports(Ledger(functools.partial(open_reader, data))).summary(2025).input_hash)
    assert hashes[0] == hashes[1]
    assert str(tmp_path) not in hashes[0]


def test_the_app_version_is_the_projects() -> None:
    pyproject = Path(__file__).resolve().parents[4] / "pyproject.toml"
    assert APP_VERSION == tomllib.loads(pyproject.read_text())["project"]["version"]


def test_the_unsupported_list_is_plans_out_of_scope_list_t507() -> None:
    plan = (Path(__file__).resolve().parents[4] / "PLAN.md").read_text()
    (line,) = [x for x in plan.splitlines() if x.startswith("- **Out of scope for v1**")]
    for item in ("lost/stolen coins", "forks/airdrops", "state taxes", "§1015(d) gift-tax basis adjustments"):
        assert item in line  # each item below is still PLAN's
    assert len(service.UNSUPPORTED) == 5
    assert all(s.endswith(("(PLAN §7)", "(tax/rules)")) for s in service.UNSUPPORTED)
