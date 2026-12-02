"""The user's block time overrides (PLAN §2 `block_time_override`, §7; ADR 0046 §6; m0020; T-501,
T-503, T-408)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from coinacct.domain.chain import Outpoint, TxOut
from coinacct.storage import block_times as bt
from coinacct.storage import tags
from coinacct.storage.accounts import AccountsError
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db
from coinacct.storage.migrations import STEPS
from coinacct.storage.tracing import TracingError
from tests.unit.services.test_ledger import STRANGER, Chain, h

AT = "2026-11-29T12:00:00+00:00"
LATER = "2026-11-29T12:05:00+00:00"
EARLIER = "2026-11-29T11:00:00+00:00"
BLOCK_TIME = datetime(2024, 3, 2, 23, 30, tzinfo=UTC)
TXID = h(5)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    c = open_db(open_data_dir(str(d)))
    record_chain(c, "regtest")
    yield c
    c.close()


def cache(conn: sqlite3.Connection) -> Chain:
    chain = Chain(conn)
    chain.tx(
        TXID,
        120,
        BLOCK_TIME,
        ((Outpoint(h(98), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (TxOut(4_900, STRANGER, "witness_v0_keyhash"),),
    )
    return chain


def _rows(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    return conn.execute(
        "SELECT id, txid, blockhash, at, made_at, withdrawn_at FROM block_time_override ORDER BY id"
    ).fetchall()


def test_an_override_is_stored_held_and_logged_as_the_users_t408(conn: sqlite3.Connection) -> None:
    cache(conn)
    when = BLOCK_TIME + timedelta(hours=1)
    new = bt.set_block_time(conn, TXID, when, made_at=AT)
    assert bt.holding(conn) == [bt.BlockTime(new, TXID, h(10_120), when, AT, None)]
    (change,) = tags.changes(conn, ("override", TXID))
    assert (change.at, change.before, change.origin) == (AT, None, "user")
    assert change.after == {
        "id": new,
        "what": "block_time",
        "blockhash": h(10_120),
        "at": "2024-03-03T00:30:00+00:00",
        "made_at": AT,
        "withdrawn_at": None,
    }


@pytest.mark.parametrize("hours", [-2, 2])
def test_an_override_within_two_hours_of_the_block_time_is_taken_adr0046(
    conn: sqlite3.Connection, hours: int
) -> None:
    cache(conn)
    bt.set_block_time(conn, TXID, BLOCK_TIME + timedelta(hours=hours), made_at=AT)
    assert len(bt.holding(conn)) == 1


@pytest.mark.parametrize("seconds", [-7201, 7201])
def test_an_override_out_of_range_is_refused_adr0046(conn: sqlite3.Connection, seconds: int) -> None:
    cache(conn)
    with pytest.raises(bt.BlockTimeConflict, match="within two hours"):
        bt.set_block_time(conn, TXID, BLOCK_TIME + timedelta(seconds=seconds), made_at=AT)
    assert _rows(conn) == []


def test_a_transaction_not_cached_confirmed_is_refused(conn: sqlite3.Connection) -> None:
    Chain(conn)
    with pytest.raises(bt.BlockTimeConflict, match="sync first"):
        bt.set_block_time(conn, TXID, BLOCK_TIME, made_at=AT)


@pytest.mark.parametrize("at", [datetime(2024, 3, 2, 23, 30), datetime(2024, 3, 2, 23, 30, 0, 5, tzinfo=UTC)])
def test_a_naive_or_fractional_time_is_refused(conn: sqlite3.Connection, at: datetime) -> None:
    cache(conn)
    with pytest.raises(ValueError, match="whole seconds"):
        bt.set_block_time(conn, TXID, at, made_at=AT)
    with pytest.raises(ValueError, match="64 hex"):
        bt.set_block_time(conn, "xyz", BLOCK_TIME, made_at=AT)


def test_changing_an_override_withdraws_the_old_one_and_withdrawing_ends_it(conn: sqlite3.Connection) -> None:
    cache(conn)
    first = bt.set_block_time(conn, TXID, BLOCK_TIME + timedelta(hours=1), made_at=AT)
    with pytest.raises(bt.BlockTimeConflict, match="already has that time"):
        bt.set_block_time(conn, TXID, BLOCK_TIME + timedelta(hours=1), made_at=LATER)
    second = bt.set_block_time(conn, TXID, BLOCK_TIME - timedelta(hours=1), made_at=LATER)
    assert [o.id for o in bt.holding(conn)] == [second]
    assert [r[5] for r in _rows(conn)] == [LATER, None]
    bt.withdraw_block_time(conn, second, at=EARLIER)  # a clock that moved back: when it was made
    assert bt.holding(conn) == []
    assert _rows(conn)[1][5] == LATER
    with pytest.raises(bt.BlockTimeConflict, match="no longer holds"):
        bt.withdraw_block_time(conn, first, at=LATER)
    kinds = [(c.before is None, c.after["withdrawn_at"]) for c in tags.changes(conn, ("override", TXID))]
    assert kinds == [(True, None), (False, LATER), (True, None), (False, LATER)]


def test_rows_are_never_deleted_replaced_or_edited_t408(conn: sqlite3.Connection) -> None:
    cache(conn)
    held = bt.set_block_time(conn, TXID, BLOCK_TIME, made_at=AT)
    row = (held, TXID, h(10_120), "2024-03-02T23:30:00+00:00", AT, None)
    for sql, params in [
        ("DELETE FROM block_time_override", ()),
        (
            "INSERT OR REPLACE INTO block_time_override (id, txid, blockhash, at, made_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (held, TXID, h(10_120), LATER, AT),
        ),
        (
            "INSERT INTO block_time_override (txid, blockhash, at, made_at) VALUES (?, ?, ?, ?)",
            (TXID, h(10_120), LATER, AT),
        ),
        (
            "INSERT INTO block_time_override (txid, blockhash, at, made_at, withdrawn_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (h(6), h(10_120), LATER, AT, LATER),
        ),
        (
            "INSERT INTO block_time_override (id, txid, blockhash, at, made_at) VALUES (0, ?, ?, ?, ?)",
            (h(7), h(10_120), LATER, AT),
        ),
        ("UPDATE block_time_override SET at = ?", (LATER,)),
        ("UPDATE block_time_override SET blockhash = ?", (h(1),)),
        ("UPDATE block_time_override SET withdrawn_at = ?", (EARLIER,)),  # before it was made
        (
            "INSERT INTO block_time_override (txid, blockhash, at, made_at) VALUES (?, ?, ?, ?)",
            (h(8), h(10_120), "2024-03-02 23:30:00", AT),
        ),  # not the app's UTC form
    ]:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, params)
    assert _rows(conn) == [row]
    conn.execute("UPDATE block_time_override SET withdrawn_at = ?", (LATER,))
    with pytest.raises(sqlite3.IntegrityError):  # never un-withdrawn
        conn.execute("UPDATE block_time_override SET withdrawn_at = NULL")


def test_the_upgrade_from_schema_19_keeps_the_data(tmp_path: Path) -> None:
    d = tmp_path / "old"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    old = open_db(data, steps=list(STEPS[:19]))
    try:
        record_chain(old, "regtest")
        cache(old)
        tags.set_mixing(old, TXID, True, at=AT)
        log = old.execute("SELECT id, at, kind, subject, before, after, origin FROM change_log").fetchall()
        cached = old.execute("SELECT txid, blockhash, height FROM tx_cache").fetchall()
    finally:
        old.close()
    conn = open_db(data)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(STEPS) == 20
        assert (
            conn.execute("SELECT id, at, kind, subject, before, after, origin FROM change_log").fetchall()
            == log
        )
        assert conn.execute("SELECT txid, blockhash, height FROM tx_cache").fetchall() == cached
        new = bt.set_block_time(conn, TXID, BLOCK_TIME, made_at=LATER)
        (row,) = conn.execute("SELECT after FROM change_log WHERE kind = 'override'").fetchall()
        assert json.loads(row[0])["id"] == new
    finally:
        conn.close()


REFUSE_LOG = (
    "CREATE TEMP TRIGGER refuse_log BEFORE INSERT ON change_log"
    " WHEN NEW.kind = 'override' BEGIN SELECT RAISE(ABORT, 'refused'); END"
)


def test_an_override_and_its_log_entry_go_in_together(conn: sqlite3.Connection) -> None:
    cache(conn)
    conn.execute(REFUSE_LOG)
    with pytest.raises(AccountsError):
        bt.set_block_time(conn, TXID, BLOCK_TIME, made_at=AT)
    assert _rows(conn) == []


def test_a_transaction_cached_in_two_blocks_is_refused(conn: sqlite3.Connection) -> None:
    """Which block's time the override is against would be ambiguous."""
    chain = cache(conn)
    chain.tx(
        TXID,
        121,
        BLOCK_TIME,
        ((Outpoint(h(98), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (TxOut(4_900, STRANGER, "witness_v0_keyhash"),),
    )
    with pytest.raises(bt.BlockTimeConflict, match="sync first"):
        bt.set_block_time(conn, TXID, BLOCK_TIME + timedelta(hours=1), made_at=AT)
    assert _rows(conn) == []


@pytest.mark.parametrize(
    ("column", "value"),
    [("at", "2026-02-30T25:61:00+00:00"), ("made_at", "2026-99-29T12:00:00+00:00")],
)
def test_a_damaged_override_is_refused_with_the_remedy_t408(
    conn: sqlite3.Connection, column: str, value: str
) -> None:
    """A row the schema's shape checks pass, but no real moment: every read refuses it, naming the
    remedy, rather than fail with no explanation."""
    cache(conn)
    bt.set_block_time(conn, TXID, BLOCK_TIME, made_at=AT)
    triggers = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'block_time_override'"
        )
    ]
    for t in triggers:
        conn.execute(f"DROP TRIGGER {t}")
    conn.execute(f"UPDATE block_time_override SET {column} = ?", (value,))  # noqa: S608 - a test's column
    with pytest.raises(TracingError, match="restore the user DB from a backup"):
        bt.holding(conn)


def _moved(conn: sqlite3.Connection, chain: Chain, height: int, when: datetime) -> None:
    """A reorg moved TXID into block `height` at `when`: its old copy is gone from the cache."""
    conn.execute("DELETE FROM tx_cache WHERE txid = ?", (TXID,))
    chain.tx(
        TXID,
        height,
        when,
        ((Outpoint(h(98), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (TxOut(4_900, STRANGER, "witness_v0_keyhash"),),
    )


def test_a_held_override_says_its_block_time_and_that_it_applies_479(conn: sqlite3.Connection) -> None:
    cache(conn)
    new = bt.set_block_time(conn, TXID, BLOCK_TIME + timedelta(hours=1), made_at=AT)
    [held] = bt.held(conn)
    assert (held.override.id, held.block_time, held.applies, held.not_applying) == (
        new,
        BLOCK_TIME,
        True,
        None,
    )


@pytest.mark.parametrize(
    ("height", "when"),
    [
        (121, BLOCK_TIME),  # another block, at the same time: set against the other block
        (121, BLOCK_TIME + timedelta(hours=4)),  # another block, far off too: still "moved"
    ],
)
def test_an_override_a_reorg_moved_says_the_new_block_time_and_that_it_no_longer_applies_479(
    conn: sqlite3.Connection, height: int, when: datetime
) -> None:
    """ADR 0046 §6: set against a block the transaction is no longer in, it no longer applies (the ledger
    blocks: `override_stale`); the listing gives the block time the transaction has now."""
    chain = cache(conn)
    bt.set_block_time(conn, TXID, BLOCK_TIME + timedelta(hours=1), made_at=AT)
    _moved(conn, chain, height, when)
    [held] = bt.held(conn)
    assert (held.block_time, held.applies, held.not_applying) == (when, False, "moved")


def test_an_override_whose_transaction_isnt_cached_has_no_block_time_and_doesnt_apply_479(
    conn: sqlite3.Connection,
) -> None:
    cache(conn)
    bt.set_block_time(conn, TXID, BLOCK_TIME + timedelta(hours=1), made_at=AT)
    conn.execute("DELETE FROM tx_cache WHERE txid = ?", (TXID,))
    [held] = bt.held(conn)
    assert (held.block_time, held.applies, held.not_applying) == (None, False, "not_cached")


def test_an_override_out_of_range_of_its_blocks_time_says_so_479(conn: sqlite3.Connection) -> None:
    """The same block, its cached time moved (a row the write would refuse got past): out of range."""
    cache(conn)
    conn.execute(
        "INSERT INTO block_time_override (txid, blockhash, at, made_at) VALUES (?, ?, ?, ?)",
        (TXID, h(10_120), (BLOCK_TIME + timedelta(hours=2, seconds=1)).isoformat(), AT),
    )
    [held] = bt.held(conn)
    assert (held.block_time, held.not_applying) == (BLOCK_TIME, "out_of_range")


def test_an_override_whose_transaction_is_cached_in_two_other_blocks_shows_no_block_time_479(
    conn: sqlite3.Connection,
) -> None:
    """Moved, and which block it is in now is ambiguous (BIP30's duplicate copies): no time is shown."""
    chain = cache(conn)
    bt.set_block_time(conn, TXID, BLOCK_TIME + timedelta(hours=1), made_at=AT)
    _moved(conn, chain, 121, BLOCK_TIME)
    chain.tx(
        TXID,
        122,
        BLOCK_TIME,
        ((Outpoint(h(98), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (TxOut(4_900, STRANGER, "witness_v0_keyhash"),),
    )
    [held] = bt.held(conn)
    assert (held.block_time, held.not_applying) == (None, "moved")


def test_the_copy_it_was_set_against_is_the_one_judged_among_two_479(conn: sqlite3.Connection) -> None:
    chain = cache(conn)
    bt.set_block_time(conn, TXID, BLOCK_TIME + timedelta(hours=1), made_at=AT)
    chain.tx(
        TXID,
        122,
        BLOCK_TIME + timedelta(hours=5),
        ((Outpoint(h(98), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (TxOut(4_900, STRANGER, "witness_v0_keyhash"),),
    )
    [held] = bt.held(conn)
    assert (held.block_time, held.not_applying) == (BLOCK_TIME, None)


def test_a_damaged_cached_copy_is_said_on_its_override_and_never_refuses_the_list_t408(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """Every override can still be listed, and so withdrawn, though one transaction's cached copy can't
    be read; the others are judged as ever."""
    chain = cache(conn)
    other = h(6)
    chain.tx(
        other,
        130,
        BLOCK_TIME,
        ((Outpoint(h(97), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (TxOut(4_900, STRANGER, "witness_v0_keyhash"),),
    )
    bt.set_block_time(conn, TXID, BLOCK_TIME + timedelta(hours=1), made_at=AT)
    bt.set_block_time(conn, other, BLOCK_TIME + timedelta(hours=1), made_at=AT)
    conn.execute("UPDATE tx_cache SET data = '{}' WHERE txid = ?", (TXID,))
    with caplog.at_level("WARNING", logger="coinacct.storage.block_times"):
        first, second = bt.held(conn)
    assert (first.override.txid, first.block_time, first.not_applying) == (TXID, None, "cache_damaged")
    assert [r.getMessage() for r in caplog.records] == [bt.CACHE_DAMAGED % 1]  # logged, and never the txid
    assert (second.override.txid, second.not_applying) == (other, None)


def test_applies_is_the_block_and_the_range_adr0046() -> None:
    o = bt.BlockTime(1, TXID, h(10_120), BLOCK_TIME + timedelta(hours=2), AT, None)
    assert bt.applies(o, h(10_120), BLOCK_TIME)  # two hours: in range
    assert not bt.applies(o, h(10_121), BLOCK_TIME)  # another block
    assert not bt.applies(o, h(10_120), BLOCK_TIME - timedelta(seconds=1))  # a second over


def test_a_confirmed_cached_copy_with_no_block_time_is_said_damaged_479(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """The ledger refuses such a copy as damage (`_CACHE_DAMAGED`); the listing says so, not "not cached"."""
    cache(conn)
    bt.set_block_time(conn, TXID, BLOCK_TIME + timedelta(hours=1), made_at=AT)
    conn.execute("UPDATE tx_cache SET data = json_set(data, '$.time', NULL) WHERE txid = ?", (TXID,))
    with caplog.at_level("WARNING", logger="coinacct.storage.block_times"):
        [held] = bt.held(conn)
    assert (held.block_time, held.not_applying) == (None, "cache_damaged")
    assert [r.getMessage() for r in caplog.records] == [bt.CACHE_DAMAGED % 1]


def test_damage_is_logged_once_per_listing_with_its_count_593(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """Two damaged copies: one line, counting both, and neither txid."""
    chain = cache(conn)
    other = h(6)
    chain.tx(
        other,
        130,
        BLOCK_TIME,
        ((Outpoint(h(97), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (TxOut(4_900, STRANGER, "witness_v0_keyhash"),),
    )
    bt.set_block_time(conn, TXID, BLOCK_TIME + timedelta(hours=1), made_at=AT)
    bt.set_block_time(conn, other, BLOCK_TIME + timedelta(hours=1), made_at=AT)
    conn.execute("UPDATE tx_cache SET data = '{}'")
    with caplog.at_level("WARNING", logger="coinacct.storage.block_times"):
        assert [x.not_applying for x in bt.held(conn)] == ["cache_damaged", "cache_damaged"]
    assert [r.getMessage() for r in caplog.records] == [bt.CACHE_DAMAGED % 2]
    assert TXID not in caplog.text and other not in caplog.text


def test_a_cached_block_time_of_zero_is_a_time_to_the_write_and_the_listing_alike_593(
    conn: sqlite3.Connection,
) -> None:
    """The write and the listing take a time of 0 as a time, not as missing: the rule the ledger's
    `_place` uses (only a missing time is damage), which this test doesn't run."""
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    Chain(conn).tx(
        TXID,
        120,
        epoch,
        ((Outpoint(h(98), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (TxOut(4_900, STRANGER, "witness_v0_keyhash"),),
    )
    bt.set_block_time(conn, TXID, epoch + timedelta(hours=1), made_at=AT)
    [held] = bt.held(conn)
    assert (held.block_time, held.not_applying) == (epoch, None)
