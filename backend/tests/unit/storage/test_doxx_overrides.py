"""The user's doxx overrides (PLAN §2 `doxx_tag.manual_override`; ADR 0010; m0017; T-408, T-504)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from coinacct.storage import accounts as ac
from coinacct.storage import overrides, tags
from coinacct.storage.accounts import ME, AccountsError
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db
from coinacct.storage.migrations import STEPS

AT = "2026-11-29T12:00:00+00:00"
LATER = "2026-11-29T12:05:00+00:00"
EARLIER = "2026-11-29T11:00:00+00:00"
TXID = "ab" * 32


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    c = open_db(open_data_dir(str(d)))
    record_chain(c, "regtest")
    yield c
    c.close()


@pytest.fixture
def exchange(conn: sqlite3.Connection) -> int:
    return ac.add_entity(conn, "Some exchange", "exchange")


def _rows(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    return conn.execute(
        "SELECT id, txid, vout, entity_id, present, made_at, withdrawn_at FROM doxx_override ORDER BY id"
    ).fetchall()


def test_an_override_is_stored_held_and_logged_as_the_users_t408(
    conn: sqlite3.Connection, exchange: int
) -> None:
    new = overrides.set_override(conn, TXID, 3, exchange, present=True, at=AT)
    assert overrides.holding(conn) == [overrides.Override(new, TXID, 3, exchange, True, AT, None)]
    (change,) = tags.changes(conn, ("override", f"{TXID}:3"))
    assert (change.at, change.before, change.origin) == (AT, None, "user")
    assert change.after == {
        "id": new,
        "what": "doxx",
        "entity_id": exchange,
        "present": True,
        "made_at": AT,
        "withdrawn_at": None,
    }


def test_the_other_answer_withdraws_the_holding_one_in_the_same_write(
    conn: sqlite3.Connection, exchange: int
) -> None:
    first = overrides.set_override(conn, TXID, 0, exchange, present=True, at=AT)
    second = overrides.set_override(conn, TXID, 0, exchange, present=False, at=LATER)
    assert _rows(conn) == [
        (first, TXID, 0, exchange, 1, AT, LATER),
        (second, TXID, 0, exchange, 0, LATER, None),
    ]
    assert [o.id for o in overrides.holding(conn)] == [second]
    log = tags.changes(conn, ("override", f"{TXID}:0"))
    assert [(c.before is None, c.after["id"], c.after["withdrawn_at"]) for c in log] == [
        (True, first, None),
        (False, first, LATER),
        (True, second, None),
    ]


def test_a_replacement_after_the_clock_moved_back_is_made_when_the_old_one_is_withdrawn_t408(
    conn: sqlite3.Connection, exchange: int
) -> None:
    first = overrides.set_override(conn, TXID, 0, exchange, present=True, at=AT)
    second = overrides.set_override(conn, TXID, 0, exchange, present=False, at=EARLIER)
    assert _rows(conn) == [
        (first, TXID, 0, exchange, 1, AT, AT),
        (second, TXID, 0, exchange, 0, AT, None),
    ]
    log = tags.changes(conn, ("override", f"{TXID}:0"))
    assert [c.at for c in log] == [AT, AT, AT]  # never made before the answer it replaces is withdrawn


def test_the_same_answer_again_is_refused_and_changes_nothing(
    conn: sqlite3.Connection, exchange: int
) -> None:
    overrides.set_override(conn, TXID, 0, exchange, present=False, at=AT)
    with pytest.raises(overrides.OverrideConflict, match="already has that answer"):
        overrides.set_override(conn, TXID, 0, exchange, present=False, at=LATER)
    assert len(_rows(conn)) == 1
    assert len(tags.changes(conn, ("override", f"{TXID}:0"))) == 1


def test_only_an_identity_knowing_owner_takes_an_override(conn: sqlite3.Connection) -> None:
    stranger = ac.add_entity(conn, "Exchange Y", "exchange", knows_identity=False)
    for entity in (stranger, ME, 999):
        with pytest.raises(overrides.OverrideConflict, match="knows your identity"):
            overrides.set_override(conn, TXID, 0, entity, present=True, at=AT)
    assert _rows(conn) == []
    assert tags.changes(conn) == []


@pytest.mark.parametrize(("txid", "vout"), [("ab" * 31, 0), ("AB" * 32, 0), (TXID, -1), (TXID, 2**32)])
def test_a_malformed_outpoint_is_refused(
    conn: sqlite3.Connection, exchange: int, txid: str, vout: int
) -> None:
    with pytest.raises(ValueError, match="outpoint"):
        overrides.set_override(conn, txid, vout, exchange, present=True, at=AT)


def test_a_malformed_time_is_refused_and_nothing_is_kept(conn: sqlite3.Connection, exchange: int) -> None:
    with pytest.raises(AccountsError, match="wasn't stored"):
        overrides.set_override(conn, TXID, 0, exchange, present=True, at="2026-11-29 12:00")
    assert _rows(conn) == []
    assert tags.changes(conn) == []


def test_a_withdrawal_is_logged_once_and_a_clock_moved_back_cant_fail_it(
    conn: sqlite3.Connection, exchange: int
) -> None:
    held = overrides.set_override(conn, TXID, 0, exchange, present=True, at=AT)
    overrides.withdraw_override(conn, held, at=EARLIER)  # before it was made: withdrawn when it was made
    assert _rows(conn) == [(held, TXID, 0, exchange, 1, AT, AT)]
    with pytest.raises(overrides.OverrideConflict, match="no longer holds"):
        overrides.withdraw_override(conn, held, at=LATER)
    with pytest.raises(overrides.OverrideConflict, match="no longer holds"):
        overrides.withdraw_override(conn, 999, at=LATER)
    assert len(tags.changes(conn, ("override", f"{TXID}:0"))) == 2


def test_an_owner_with_an_override_cant_be_deleted(conn: sqlite3.Connection, exchange: int) -> None:
    overrides.set_override(conn, TXID, 0, exchange, present=True, at=AT)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM entity WHERE id = ?", (exchange,))


# --- The schema's rules (m0017), each refused at the DB, whoever writes (T-408) ----------------------

_INSERT = (
    "INSERT INTO doxx_override (id, txid, vout, entity_id, present, made_at, withdrawn_at)"
    " VALUES (?, ?, ?, ?, ?, ?, ?)"
)


def _good(exchange: int, **changes: object) -> tuple[object, ...]:
    row: dict[str, object] = {
        "id": None,
        "txid": TXID,
        "vout": 0,
        "entity_id": exchange,
        "present": 1,
        "made_at": AT,
        "withdrawn_at": None,
    }
    row.update(changes)
    return tuple(row.values())


@pytest.mark.parametrize(
    "change",
    [
        {"txid": None},
        {"txid": "ab" * 31},
        {"txid": "AB" * 32},
        {"vout": -1},
        {"vout": 2**32},
        {"vout": 1.5},  # STRICT: an integer only
        {"entity_id": None},
        {"entity_id": 999},  # no such owner
        {"present": 2},
        {"present": None},
        {"made_at": None},
        {"made_at": "2026-11-29T12:00:00Z"},
        {"made_at": "2026-11-29T12:00:00+01:00"},
        {"withdrawn_at": AT},  # never stored already withdrawn
        {"id": 0},
        {"id": -5},
    ],
)
def test_the_schema_refuses_a_bad_row_t408(
    conn: sqlite3.Connection, exchange: int, change: dict[str, object]
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(_INSERT, _good(exchange, **change))
    assert _rows(conn) == []


def test_the_schema_keeps_every_row_t408(conn: sqlite3.Connection, exchange: int) -> None:
    held = overrides.set_override(conn, TXID, 0, exchange, present=True, at=AT)
    refused = [
        ("DELETE FROM doxx_override", ()),
        (_INSERT.replace("INSERT", "INSERT OR REPLACE"), _good(exchange, id=held)),
        (_INSERT.replace("INSERT", "INSERT OR REPLACE"), _good(exchange, present=0)),  # same coin and owner
        ("UPDATE doxx_override SET present = 0", ()),
        ("UPDATE doxx_override SET vout = 1", ()),
        ("UPDATE doxx_override SET made_at = ?", (LATER,)),
        ("UPDATE doxx_override SET withdrawn_at = ?", (EARLIER,)),  # before it was made
    ]
    for sql, args in refused:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, args)
    conn.execute("UPDATE doxx_override SET withdrawn_at = ?", (LATER,))
    with pytest.raises(sqlite3.IntegrityError):  # once only
        conn.execute("UPDATE doxx_override SET withdrawn_at = ?", (LATER,))
    with pytest.raises(sqlite3.IntegrityError):  # never un-withdrawn
        conn.execute("UPDATE doxx_override SET withdrawn_at = NULL")
    assert _rows(conn) == [(held, TXID, 0, exchange, 1, AT, LATER)]


def test_the_upgrade_from_schema_16_keeps_the_data(tmp_path: Path) -> None:
    d = tmp_path / "old"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    old = open_db(data, steps=list(STEPS[:16]))
    try:
        record_chain(old, "regtest")
        exchange = ac.add_entity(old, "Some exchange", "exchange")
        tags.set_mixing(old, TXID, True, at=AT)
        log = old.execute("SELECT id, at, kind, subject, before, after, origin FROM change_log").fetchall()
    finally:
        old.close()
    conn = open_db(data)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(STEPS)
        assert (
            conn.execute("SELECT id, at, kind, subject, before, after, origin FROM change_log").fetchall()
            == log
        )
        new = overrides.set_override(conn, TXID, 0, exchange, present=True, at=LATER)
        (row,) = conn.execute("SELECT after FROM change_log WHERE kind = 'override'").fetchall()
        assert json.loads(row[0])["id"] == new
    finally:
        conn.close()


REFUSE_LOG = (
    "CREATE TEMP TRIGGER refuse_log BEFORE INSERT ON change_log"
    " WHEN NEW.kind = 'override' BEGIN SELECT RAISE(ABORT, 'refused'); END"
)


def test_an_override_whose_log_row_is_refused_isnt_stored_or_withdrawn_t408(
    conn: sqlite3.Connection, exchange: int
) -> None:
    """The row and its log entry are one write: a refused log entry leaves neither (T-408)."""
    conn.execute(REFUSE_LOG)
    with pytest.raises(AccountsError, match="wasn't stored"):
        overrides.set_override(conn, TXID, 0, exchange, present=True, at=AT)
    assert _rows(conn) == []
    conn.execute("DROP TRIGGER refuse_log")
    held = overrides.set_override(conn, TXID, 0, exchange, present=True, at=AT)
    conn.execute(REFUSE_LOG)
    with pytest.raises(AccountsError, match="wasn't stored"):  # a replacement withdraws nothing either
        overrides.set_override(conn, TXID, 0, exchange, present=False, at=LATER)
    with pytest.raises(AccountsError, match="wasn't withdrawn"):
        overrides.withdraw_override(conn, held, at=LATER)
    assert _rows(conn) == [(held, TXID, 0, exchange, 1, AT, None)]
    assert len(tags.changes(conn, ("override", f"{TXID}:0"))) == 1
