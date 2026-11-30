"""Remembered suggestion rejections (ADR 0047; m0016; THREAT_MODEL T-408, T-504)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from coinacct.storage import accounts as ac
from coinacct.storage import tags
from coinacct.storage.accounts import AccountsError
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db
from coinacct.storage.migrations import STEPS

AT = "2026-11-29T12:00:00+00:00"
LATER = "2026-11-29T12:05:00+00:00"
EARLIER = "2026-11-29T11:00:00+00:00"
SCRIPT = "0014" + "dd" * 20  # the suggested address, which the user DB doesn't hold
OTHER = "0014" + "ee" * 20  # a co-spent input the user DB holds
TXID = "ab" * 32
BLOCK = "cd" * 32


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


def _cache(conn: sqlite3.Connection) -> None:
    """The source transaction, cached in its block, as a graph read would have cached it."""
    conn.execute("INSERT INTO tx_cache (txid, blockhash, height, data) VALUES (?, ?, 1, '{}')", (TXID, BLOCK))


def _guard(exchange: int) -> tags.SuggestionGuard:
    return tags.SuggestionGuard(TXID, BLOCK, None, ((OTHER, exchange, None),))


@pytest.fixture
def ready(conn: sqlite3.Connection, exchange: int) -> tags.SuggestionGuard:
    """A transaction where SCRIPT is co-spent with the exchange's OTHER: what a rejection rests on."""
    tags.tag_address(
        conn, OTHER, text=None, entity_id=exchange, tax_account_id=None, label="", client_ids=[], at=AT
    )
    _cache(conn)
    return _guard(exchange)


def _rows(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    return conn.execute(
        "SELECT id, kind, script_hex, entity_id, source_txid, rejected_at, withdrawn_at"
        " FROM suggestion_rejection ORDER BY id"
    ).fetchall()


def _log(conn: sqlite3.Connection) -> list[tags.Change]:
    return [c for c in tags.changes(conn) if c.kind == "suggestion_rejection"]


def test_a_rejection_is_stored_and_logged_as_the_users_t408(
    conn: sqlite3.Connection, exchange: int, ready: tags.SuggestionGuard
) -> None:
    rid = tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=AT)
    assert _rows(conn) == [(rid, "cospend", SCRIPT, exchange, TXID, AT, None)]
    (logged,) = _log(conn)
    assert (logged.at, logged.subject, logged.before, logged.origin) == (AT, SCRIPT, None, "user")
    assert logged.after == {
        "id": rid,
        "kind": "cospend",
        "entity_id": exchange,
        "source_txid": TXID,
        "rejected_at": AT,
        "withdrawn_at": None,
    }
    assert tags.holding_rejections(conn, [SCRIPT, OTHER], 10) == [
        tags.Rejection(rid, "cospend", SCRIPT, exchange, TXID, AT, None)
    ]


def test_a_withdrawal_sets_withdrawn_at_and_is_logged_with_before_and_after_t408(
    conn: sqlite3.Connection, exchange: int, ready: tags.SuggestionGuard
) -> None:
    rid = tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=AT)
    tags.withdraw_rejection(conn, rid, at=LATER)
    assert _rows(conn)[0][-1] == LATER
    made, undone = _log(conn)
    assert (undone.at, undone.subject, undone.origin) == (LATER, SCRIPT, "user")
    assert undone.before == made.after
    assert undone.after == {**made.after, "withdrawn_at": LATER}
    assert tags.holding_rejections(conn, [SCRIPT], 10) == []
    with pytest.raises(tags.TagConflict, match="no longer holds"):  # once only
        tags.withdraw_rejection(conn, rid, at=LATER)
    with pytest.raises(tags.TagConflict, match="no longer holds"):  # an unknown id
        tags.withdraw_rejection(conn, rid + 1, at=LATER)
    # rejecting the same owner again adds a new row
    again = tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=LATER)
    assert again != rid and [r[0] for r in _rows(conn)] == [rid, again]


def test_a_withdrawal_after_the_clock_moved_back_takes_the_rejections_time_adr0047(
    conn: sqlite3.Connection, exchange: int, ready: tags.SuggestionGuard
) -> None:
    rid = tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=AT)
    tags.withdraw_rejection(conn, rid, at=EARLIER)
    assert _rows(conn)[0][-1] == AT
    assert _log(conn)[-1].at == AT


def test_a_rejection_that_already_holds_is_refused_with_a_fixed_message(
    conn: sqlite3.Connection, exchange: int, ready: tags.SuggestionGuard
) -> None:
    tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=AT)
    with pytest.raises(tags.TagConflict) as refused:
        tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=LATER)
    assert str(refused.value) == tags.HOLDS
    assert len(_rows(conn)) == 1 and len(_log(conn)) == 1


def test_a_rejection_is_refused_when_what_it_rested_on_changed_t504(
    conn: sqlite3.Connection, exchange: int, ready: tags.SuggestionGuard
) -> None:
    person = ac.add_entity(conn, "A person", "person")
    # the co-spent input was retagged since the suggestion was computed
    tags.tag_address(
        conn, OTHER, text=None, entity_id=person, tax_account_id=None, label="", client_ids=[], at=AT
    )
    with pytest.raises(tags.TagConflict, match="changed since"):
        tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=AT)
    # the suggested address was recorded since
    tags.tag_address(
        conn, OTHER, text=None, entity_id=exchange, tax_account_id=None, label="", client_ids=[], at=AT
    )
    tags.tag_address(
        conn, SCRIPT, text=None, entity_id=person, tax_account_id=None, label="", client_ids=[], at=AT
    )
    with pytest.raises(tags.TagConflict) as refused:
        tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=AT)
    assert str(refused.value) == tags.TAGGED_SINCE
    assert _rows(conn) == [] and _log(conn) == []


def test_a_rejection_is_refused_for_a_transaction_queued_or_flagged_since_t506(
    conn: sqlite3.Connection, exchange: int, ready: tags.SuggestionGuard
) -> None:
    tags.set_mixing(conn, TXID, True, at=AT)
    with pytest.raises(tags.TagConflict, match="changed since"):
        tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=AT)
    assert _rows(conn) == []


def test_an_accepted_suggestion_is_refused_for_a_rejected_owner_adr0047(
    conn: sqlite3.Connection, exchange: int, ready: tags.SuggestionGuard
) -> None:
    tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=AT)
    with pytest.raises(tags.TagConflict) as refused:
        tags.tag_address(
            conn,
            SCRIPT,
            text=None,
            entity_id=exchange,
            tax_account_id=None,
            label="",
            client_ids=[],
            at=AT,
            origin="suggestion",
            guard=ready,
        )
    assert str(refused.value) == tags.REJECTED
    assert tags.address_history(conn, SCRIPT)[-1].kind == "suggestion_rejection"


def test_tagging_by_hand_withdraws_a_rejection_of_that_owner_only_adr0047(
    conn: sqlite3.Connection, exchange: int, ready: tags.SuggestionGuard
) -> None:
    person = ac.add_entity(conn, "A person", "person")
    of_exchange = tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=AT)
    tags.tag_address(
        conn, SCRIPT, text=None, entity_id=person, tax_account_id=None, label="", client_ids=[], at=AT
    )
    assert [r.id for r in tags.holding_rejections(conn, [SCRIPT], 10)] == [of_exchange]  # another owner
    tags.tag_address(
        conn, SCRIPT, text=None, entity_id=exchange, tax_account_id=None, label="", client_ids=[], at=LATER
    )
    assert tags.holding_rejections(conn, [SCRIPT], 10) == []
    # its history holds the tag, the rejection and its withdrawal, as the user's
    assert [(c.kind, c.origin) for c in tags.address_history(conn, SCRIPT)] == [
        ("suggestion_rejection", "user"),
        ("address_tag", "user"),
        ("suggestion_rejection", "user"),
        ("address_tag", "user"),
    ]


def test_a_refused_tag_keeps_the_rejection_it_would_have_withdrawn_t408(
    conn: sqlite3.Connection, exchange: int, ready: tags.SuggestionGuard
) -> None:
    rid = tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=AT)
    with pytest.raises(AccountsError):  # `at` fails the change log's CHECK: the whole write is undone
        tags.tag_address(
            conn,
            SCRIPT,
            text=None,
            entity_id=exchange,
            tax_account_id=None,
            label="",
            client_ids=[],
            at="bad",
        )
    assert [r.id for r in tags.holding_rejections(conn, [SCRIPT], 10)] == [rid]
    assert len(_log(conn)) == 1


def test_a_rejection_whose_log_row_is_refused_isnt_stored_t408(
    conn: sqlite3.Connection, exchange: int, ready: tags.SuggestionGuard
) -> None:
    conn.execute(
        "CREATE TEMP TRIGGER refuse_log BEFORE INSERT ON change_log"
        " WHEN NEW.kind = 'suggestion_rejection' BEGIN SELECT RAISE(ABORT, 'refused'); END"
    )
    with pytest.raises(AccountsError):
        tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=AT)
    assert _rows(conn) == []
    conn.execute("DROP TRIGGER refuse_log")
    rid = tags.reject_cospend(conn, SCRIPT, exchange, guard=ready, at=AT)
    conn.execute(
        "CREATE TEMP TRIGGER refuse_log BEFORE INSERT ON change_log"
        " WHEN NEW.kind = 'suggestion_rejection' BEGIN SELECT RAISE(ABORT, 'refused'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        tags.withdraw_rejection(conn, rid, at=LATER)
    assert _rows(conn)[0][-1] is None


def test_the_reads_stop_one_row_past_their_limit_t205(
    conn: sqlite3.Connection, exchange: int, ready: tags.SuggestionGuard
) -> None:
    scripts = [f"0014{i:040x}" for i in range(1, 6)]
    for s in scripts:
        tags.reject_cospend(conn, s, exchange, guard=ready, at=AT)
    assert len(tags.holding_rejections(conn, scripts, 3)) == 4
    assert len(tags.holding_rejections(conn, scripts, 5)) == 5
    assert [r.script_hex for r in tags.holding_rejections(conn, scripts[:2], 5)] == scripts[:2]
    first = tags.rejections_page(conn, 0, 2)
    assert [r.script_hex for r in first] == scripts[:3]
    assert [r.script_hex for r in tags.rejections_page(conn, first[1].id, 2)] == scripts[2:5]
    tags.withdraw_rejection(conn, first[0].id, at=LATER)
    assert [r.script_hex for r in tags.rejections_page(conn, 0, 10)] == scripts[1:]


# --- The schema's rules (m0016), each refused at the DB, whoever writes (T-408) ----------------------

_INSERT = (
    "INSERT INTO suggestion_rejection (id, kind, script_hex, entity_id, source_txid, rejected_at,"
    " withdrawn_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
)


def _good(exchange: int, **changes: object) -> tuple[object, ...]:
    row: dict[str, object] = {
        "id": None,
        "kind": "cospend",
        "script_hex": SCRIPT,
        "entity_id": exchange,
        "source_txid": TXID,
        "rejected_at": AT,
        "withdrawn_at": None,
    }
    row.update(changes)
    return tuple(row.values())


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "graph"},
        {"kind": None},
        {"script_hex": None},
        {"script_hex": ""},
        {"script_hex": "0"},  # odd length
        {"script_hex": "00AB"},  # upper case
        {"script_hex": "zz"},
        {"entity_id": None},
        {"entity_id": 999},  # no such owner
        {"source_txid": None},
        {"source_txid": "ab" * 31},
        {"source_txid": "AB" * 32},
        {"rejected_at": None},
        {"rejected_at": "2026-11-29T12:00:00Z"},  # not the app's form
        {"rejected_at": "2026-11-29T12:00:00.5+00:00"},
        {"withdrawn_at": AT},  # already withdrawn
        {"id": 0},
        {"id": -1},
    ],
)
def test_the_schema_refuses_a_malformed_rejection_t408(
    conn: sqlite3.Connection, exchange: int, change: dict[str, object]
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(_INSERT, _good(exchange, **change))
    assert _rows(conn) == []


def test_the_schema_keeps_one_holding_rejection_per_address_and_owner_t408(
    conn: sqlite3.Connection, exchange: int
) -> None:
    conn.execute(_INSERT, _good(exchange, id=1))
    for verb in ("INSERT", "INSERT OR REPLACE", "REPLACE"):
        with pytest.raises(sqlite3.IntegrityError):  # the same pair while it holds, under a new id
            conn.execute(_INSERT.replace("INSERT", verb, 1), _good(exchange, id=2))
        with pytest.raises(sqlite3.IntegrityError):  # the same id
            conn.execute(_INSERT.replace("INSERT", verb, 1), _good(exchange, id=1, script_hex=OTHER))
    with pytest.raises(sqlite3.IntegrityError):  # the unique index alone, with the trigger gone
        conn.execute("DROP TRIGGER suggestion_rejection_no_replace")
        conn.execute(_INSERT, _good(exchange, id=2))
    assert len(_rows(conn)) == 1


def test_the_schema_lets_a_rejection_only_be_withdrawn_once_t408(
    conn: sqlite3.Connection, exchange: int
) -> None:
    person = ac.add_entity(conn, "A person", "person")
    conn.execute(_INSERT, _good(exchange, id=1))
    for sql, args in [
        ("UPDATE suggestion_rejection SET kind = 'cospend', script_hex = ?", (OTHER,)),
        ("UPDATE suggestion_rejection SET entity_id = ?", (person,)),
        ("UPDATE suggestion_rejection SET source_txid = ?", ("ef" * 32,)),
        ("UPDATE suggestion_rejection SET rejected_at = ?", (EARLIER,)),
        ("UPDATE suggestion_rejection SET id = 2", ()),
        ("UPDATE suggestion_rejection SET withdrawn_at = ?", (EARLIER,)),  # before it was made
        ("DELETE FROM suggestion_rejection", ()),
    ]:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, args)
    conn.execute("UPDATE suggestion_rejection SET withdrawn_at = ?", (LATER,))
    for sql, args in [
        ("UPDATE suggestion_rejection SET withdrawn_at = ?", (AT,)),  # a second time
        ("UPDATE suggestion_rejection SET withdrawn_at = NULL", ()),  # back to holding
        ("DELETE FROM suggestion_rejection", ()),
    ]:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, args)
    assert _rows(conn) == [(1, "cospend", SCRIPT, exchange, TXID, AT, LATER)]
    # once withdrawn, the pair may hold again, as a new row
    conn.execute(_INSERT, _good(exchange, id=2))


def test_an_owner_with_a_rejection_cant_be_deleted_t408(conn: sqlite3.Connection, exchange: int) -> None:
    conn.execute(_INSERT, _good(exchange, id=1))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM entity WHERE id = ?", (exchange,))


@pytest.mark.parametrize("origin", ["import", "descriptor", "discovery", "heuristic", "suggestion", None])
def test_a_rejections_log_row_must_be_the_users_t408(conn: sqlite3.Connection, origin: str | None) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO change_log (at, kind, subject, after, origin)"
            " VALUES (?, 'suggestion_rejection', ?, '{}', ?)",
            (AT, SCRIPT, origin),
        )
    conn.execute(
        "INSERT INTO change_log (at, kind, subject, after, origin)"
        " VALUES (?, 'suggestion_rejection', ?, '{}', 'user')",
        (AT, SCRIPT),
    )


def test_the_upgrade_from_schema_15_keeps_every_change_log_row_and_its_rules_t408(tmp_path: Path) -> None:
    d = tmp_path / "old"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    old = open_db(data, steps=list(STEPS[:15]))
    try:
        record_chain(old, "regtest")
        exchange = ac.add_entity(old, "Some exchange", "exchange")
        tags.set_mixing(old, TXID, True, at=AT)
        tags.set_mixing(old, TXID, False, at=AT)
        # OTHER as the exchange's, written as schema 15's app would (before m0016's table exists)
        old.execute(
            "INSERT INTO address (script_hex, entity_id, label, source) VALUES (?, ?, '', 'manual')",
            (OTHER, exchange),
        )
        rows = old.execute(
            "SELECT id, at, kind, subject, before, after, origin FROM change_log ORDER BY id"
        ).fetchall()
        triggers = old.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'change_log'"
            " ORDER BY name"
        ).fetchall()
    finally:
        old.close()
    conn = open_db(data)
    try:
        assert (
            conn.execute(
                "SELECT id, at, kind, subject, before, after, origin FROM change_log ORDER BY id"
            ).fetchall()
            == rows
        )
        # m0011's triggers, recreated unchanged
        assert (
            conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'change_log'"
                " ORDER BY name"
            ).fetchall()
            == triggers
        )
        for sql in ("UPDATE change_log SET subject = 'x'", "DELETE FROM change_log"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(sql)
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(
                "INSERT OR REPLACE INTO change_log (id, at, kind, subject, after, origin)"
                " VALUES (?, ?, 'tx_flag', ?, '{}', 'user')",
                (rows[0][0], AT, TXID),
            )
        with pytest.raises(sqlite3.IntegrityError, match="names its origin"):
            conn.execute(
                "INSERT INTO change_log (at, kind, subject, after) VALUES (?, 'event', '1', '{}')", (AT,)
            )
        with pytest.raises(sqlite3.IntegrityError):  # only a mixing flag may be the app's heuristic
            conn.execute(
                "INSERT INTO change_log (at, kind, subject, after, origin)"
                " VALUES (?, 'event', '1', '{}', 'heuristic')",
                (AT,),
            )
        with pytest.raises(sqlite3.IntegrityError):  # the kinds are still a closed list
            conn.execute(
                "INSERT INTO change_log (at, kind, subject, after, origin)"
                " VALUES (?, 'lot', '1', '{}', 'user')",
                (AT,),
            )
        _cache(conn)
        guard = tags.SuggestionGuard(TXID, BLOCK, False, ((OTHER, exchange, None),))  # flag cleared
        rid = tags.reject_cospend(conn, SCRIPT, exchange, guard=guard, at=LATER)
        assert tags.changes(conn)[-1].id == rows[-1][0] + 1
        assert tags.holding_rejections(conn, [SCRIPT], 1)[0].id == rid
    finally:
        conn.close()


def test_the_kinds_origin_check_alone_refuses_a_row_with_no_origin_t408(conn: sqlite3.Connection) -> None:
    """The CHECK holds on its own: with m0010's NULL-origin trigger gone, a rejection's log row still
    needs origin `user` (the coalesce in m0016)."""
    conn.execute("DROP TRIGGER change_log_names_its_origin")
    with pytest.raises(sqlite3.IntegrityError, match="suggestion_rejection_is_the_users"):
        conn.execute(
            "INSERT INTO change_log (at, kind, subject, after) VALUES (?, 'suggestion_rejection', ?, '{}')",
            (AT, SCRIPT),
        )
