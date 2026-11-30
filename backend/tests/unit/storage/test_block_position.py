"""A cached transaction's position in its block (ADR 0046 §5; m0018; THREAT_MODEL T-207)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from coinacct.domain.chain import Outpoint, Tx, TxIn, TxOut
from coinacct.storage import chain_cache as cc
from coinacct.storage.chain_state import Tip, record_chain, set_tip
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import DbError, open_db
from coinacct.storage.migrations import STEPS

TIP = Tip("ee" * 32, 500)
BLOCK = "bb" * 32
TXID, BASE = "11" * 32, "22" * 32
SCRIPT = "0014" + "ab" * 20


def tx(txid: str = TXID, *, coinbase: bool = False) -> Tx:
    spent = (
        TxIn(None, 0xFFFFFFFF)
        if coinbase
        else TxIn(Outpoint("33" * 32, 0), 0xFFFFFFFD, TxOut(9_000, SCRIPT, "x"))
    )
    return Tx(txid, BLOCK, 101, 1_700_000_000, (spent,), (TxOut(8_000, SCRIPT, "witness_v0_keyhash"),))


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    c = open_db(open_data_dir(str(d)))
    record_chain(c, "regtest")
    set_tip(c, TIP)
    cc.put_tx(c, tx(), 400, TIP)
    yield c
    c.close()


def test_a_position_is_set_once_and_read_back(conn: sqlite3.Connection) -> None:
    assert cc.position(conn, TXID, BLOCK) is None
    cc.put_position(conn, TXID, BLOCK, 5, TIP)
    assert cc.position(conn, TXID, BLOCK) == 5
    cc.put_position(conn, TXID, BLOCK, 5, TIP)  # the same again: a no-op
    with pytest.raises(DbError, match="can't change"):
        cc.put_position(conn, TXID, BLOCK, 6, TIP)
    assert cc.position(conn, TXID, BLOCK) == 5


def test_only_a_cached_transaction_has_a_position(conn: sqlite3.Connection) -> None:
    with pytest.raises(DbError, match="only a cached transaction"):
        cc.put_position(conn, BASE, BLOCK, 1, TIP)
    with pytest.raises(DbError, match="only a cached transaction"):
        cc.put_position(conn, TXID, "cc" * 32, 1, TIP)  # cached, but not in that block
    assert cc.position(conn, BASE, BLOCK) is None


def test_the_coinbase_and_only_it_is_at_0(conn: sqlite3.Connection) -> None:
    with pytest.raises(DbError, match="coinbase"):
        cc.put_position(conn, TXID, BLOCK, 0, TIP)
    cc.put_tx(conn, tx(BASE, coinbase=True), 400, TIP)
    with pytest.raises(DbError, match="coinbase"):
        cc.put_position(conn, BASE, BLOCK, 1, TIP)
    cc.put_position(conn, BASE, BLOCK, 0, TIP)
    assert cc.position(conn, BASE, BLOCK) == 0


def test_a_position_from_another_tip_is_stale_t207(conn: sqlite3.Connection) -> None:
    with pytest.raises(cc.StaleTipError):
        cc.put_position(conn, TXID, BLOCK, 3, Tip("ff" * 32, 501))
    assert cc.position(conn, TXID, BLOCK) is None


@pytest.mark.parametrize("bad", [-1, True, 1.0, "3"])
def test_a_malformed_position_is_refused(conn: sqlite3.Connection, bad: object) -> None:
    with pytest.raises(ValueError, match="position"):
        cc.put_position(conn, TXID, BLOCK, bad, TIP)  # type: ignore[arg-type]


def test_the_schema_refuses_a_negative_position(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE tx_cache SET position = -1")


def test_a_reorg_removes_the_position_with_its_row_t207(conn: sqlite3.Connection) -> None:
    cc.put_position(conn, TXID, BLOCK, 2, TIP)
    cc.invalidate_above(conn, Tip("dd" * 32, 300))
    assert cc.position(conn, TXID, BLOCK) is None
    assert conn.execute("SELECT COUNT(*) FROM tx_cache").fetchone()[0] == 0


def test_the_upgrade_from_schema_17_keeps_the_cache_with_no_positions(tmp_path: Path) -> None:
    d = tmp_path / "old"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    old = open_db(data, steps=list(STEPS[:17]))
    try:
        record_chain(old, "regtest")
        set_tip(old, TIP)
        cc.put_tx(old, tx(), 400, TIP)
        rows = old.execute("SELECT txid, blockhash, height, data FROM tx_cache").fetchall()
    finally:
        old.close()
    conn = open_db(data)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(STEPS)
        assert conn.execute("SELECT txid, blockhash, height, data FROM tx_cache").fetchall() == rows
        assert cc.position(conn, TXID, BLOCK) is None
        cc.put_position(conn, TXID, BLOCK, 1, TIP)
        assert cc.get_tx(conn, TXID, BLOCK) == tx()  # the row itself unchanged
    finally:
        conn.close()
