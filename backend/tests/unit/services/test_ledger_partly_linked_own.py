"""T-508's release blocker (#293): a coin its links cover only in part, in a transaction that spends the
user's own coins, must never let a report through with its uncovered part unaccounted for. Such a coin
isn't a receipt from outside (ADR 0041 §4), so it isn't passed as one; each way it can arise blocks every
report instead: a traced spend's outputs hold that spend's lots, so a link onto one is a bad link
(§2.6), whether an event records the spend or not; an unrecorded spend paying anyone else blocks
(`unclassified_output`); and a spend from a wallet that isn't traced blocks through that wallet. The
"every report blocks" checks hold through those other blocks too; the `bad_link` assertions are what pin
`_part_of_own_coin`, which makes the partly linked arrival block itself."""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from coinacct.domain.chain import TxOut
from coinacct.services.ledger import Ledger, Unchecked
from coinacct.services.reports import Reports
from coinacct.storage import events as ev
from coinacct.storage import tracing as tr
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.tax.reports import Blocked
from tests.unit.services.test_ledger import (
    AT,
    KEYHASH,
    OTHER_SCRIPT,
    SPENT,
    STRANGER,
    WALLET_SCRIPT,
    Chain,
    D,
    h,
)
from tests.unit.services.test_ledger_unnamed import MOVED, unnamed, untraced


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Ledger]]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    conn = open_db(data)
    record_chain(conn, "regtest")
    yield conn, Ledger(functools.partial(open_reader, data))
    conn.close()


@pytest.fixture
def chain(db: tuple[sqlite3.Connection, Ledger]) -> Chain:
    return Chain(db[0])


def _partly_linked_buy(conn: sqlite3.Connection, account: int, txid: str, vout: int, when: datetime) -> int:
    """A buy of 200 sats recorded a minute before `txid`'s block, linked to 200 sats of output `vout`."""
    buy = ev.add_event(conn, ev.Event("buy", account, when - timedelta(minutes=1), 200, D("2.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(txid, vout, 200), at=AT)
    return buy


def _every_report_blocks(ledger: Ledger) -> None:
    reports = Reports(ledger)
    for out in (
        reports.form_8949(2024),
        reports.income(2024),
        reports.summary(2024),
        reports.audit_trail(2024),
        reports.holdings(MOVED.date() + timedelta(days=400)),
    ):
        assert isinstance(out.report, Blocked)


def test_a_link_onto_part_of_a_recorded_spends_change_is_a_bad_link_t508(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    chain.bought()
    chain.spend()  # 390 sats of change back to the wallet, output 1
    buy = _partly_linked_buy(conn, chain.wallet, h(2), 1, SPENT)
    assert ledger.run().unchecked == (Unchecked(buy, "bad_link"),)
    _every_report_blocks(ledger)


def test_a_link_onto_part_of_an_unrecorded_consolidation_is_a_bad_link_t508(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    chain.bought()
    unnamed(chain, (TxOut(990, WALLET_SCRIPT, KEYHASH),))
    buy = _partly_linked_buy(conn, chain.wallet, h(60), 0, MOVED)
    assert ledger.run().unchecked == (Unchecked(buy, "bad_link"),)
    _every_report_blocks(ledger)


def test_a_link_onto_part_of_an_unrecorded_self_transfer_is_a_bad_link_t508(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    chain.bought()
    key = unnamed(chain, (TxOut(990, OTHER_SCRIPT, KEYHASH),))
    buy = _partly_linked_buy(conn, chain.other, h(60), 0, MOVED)
    run = ledger.run()
    assert Unchecked(buy, "bad_link") in run.unchecked
    assert untraced(run) == [(key, "unclassified_output")]  # no event says where the coin went
    _every_report_blocks(ledger)


def test_a_partly_linked_coin_from_an_unrecorded_payment_blocks_t508(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    chain.bought()
    key = unnamed(chain, (TxOut(600, STRANGER, KEYHASH), TxOut(390, WALLET_SCRIPT, KEYHASH)))
    _partly_linked_buy(conn, chain.wallet, h(60), 1, MOVED)
    run = ledger.run()
    assert run.blocking and (key, "unclassified_output") in untraced(run)
    _every_report_blocks(ledger)


def test_a_link_onto_part_of_a_coin_an_untraced_wallets_spend_made_is_a_bad_link_t508(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The spending wallet has no tracking start, so its spend isn't traced: the reports blocked through
    that wallet already (`no_tracking_start`), but not through the link. The coin isn't a receipt from
    outside, so nothing accounts for the 790 sats the link doesn't cover: the link blocks itself now."""
    conn, ledger = db
    chain.bought()
    unnamed(chain, (TxOut(990, OTHER_SCRIPT, KEYHASH),))
    tr.clear_tracking_start(conn, chain.wallet, at=AT)
    buy = _partly_linked_buy(conn, chain.other, h(60), 0, MOVED)
    assert Unchecked(buy, "bad_link") in ledger.run().unchecked
    _every_report_blocks(ledger)


def test_links_covering_the_whole_of_such_a_coin_still_run_t508(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Covered whole, the arrival accounts for every sat of the coin, so nothing is left without a lot:
    only a partial cover blocks."""
    conn, ledger = db
    chain.bought()
    unnamed(chain, (TxOut(990, OTHER_SCRIPT, KEYHASH),))
    tr.clear_tracking_start(conn, chain.wallet, at=AT)
    buy = ev.add_event(
        conn, ev.Event("buy", chain.other, MOVED - timedelta(minutes=1), 990, D("9.90")), at=AT
    )
    tr.add_link(conn, buy, tr.Link(h(60), 0, 990), at=AT)
    assert not [u for u in ledger.run().unchecked if isinstance(u, Unchecked) and u.event == buy]


def test_one_whole_link_doesnt_excuse_a_partial_one_t508(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """An arrival with two links into such a transaction, one covering its output whole and one only
    part of another, still blocks: every coin it links must be covered whole."""
    conn, ledger = db
    chain.bought()
    unnamed(chain, (TxOut(600, OTHER_SCRIPT, KEYHASH), TxOut(390, OTHER_SCRIPT, KEYHASH)))
    tr.clear_tracking_start(conn, chain.wallet, at=AT)
    buy = ev.add_event(
        conn, ev.Event("buy", chain.other, MOVED - timedelta(minutes=1), 700, D("7.00")), at=AT
    )
    tr.add_link(conn, buy, tr.Link(h(60), 0, 600), at=AT)
    tr.add_link(conn, buy, tr.Link(h(60), 1, 100), at=AT)
    assert Unchecked(buy, "bad_link") in ledger.run().unchecked
