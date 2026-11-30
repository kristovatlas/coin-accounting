"""The user's doxx overrides (PLAN §2 `doxx_tag.manual_override`, §5; ADR 0010; THREAT_MODEL T-408,
T-504, T-505; `migrations/m0017_doxx_overrides`).

An override is the user's answer about one of their coins and one identity-knowing owner: `present`
says the owner can link the coin, otherwise that it can't. The engine applies every holding override
(`doxx.engine.Override`): an added link is certain (`manual`) and propagates; a removed one stays
removed. Overrides persist: none is deleted, and changing an answer withdraws the old one in the same
transaction as the new one goes in.

Each override and withdrawal is logged in the same transaction, as kind `override`, origin `user`,
with the outpoint (`<txid>:<vout>`) as the subject.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any, Final

from coinacct.domain.chain import is_hash
from coinacct.storage.accounts import ME, AccountsError
from coinacct.storage.change_log import append
from coinacct.storage.db import transaction

MAX_VOUT: Final = 0xFFFFFFFF
NOT_IDENTITY: Final = "that owner can't link coins to you: only one that knows your identity can"
ALREADY: Final = "that coin already has that answer for that owner"
NOT_HOLDING: Final = "that override no longer holds: reload"


class OverrideConflict(AccountsError):
    """An override refused because of what the user DB holds now (a fixed message)."""


@dataclass(frozen=True, slots=True)
class Override:
    id: int
    txid: str
    vout: int
    entity_id: int
    present: bool  # True: the owner can link the coin; False: it can't
    made_at: str
    withdrawn_at: str | None  # None while it holds


_COLUMNS: Final = "id, txid, vout, entity_id, present, made_at, withdrawn_at"


def _override(row: Sequence[Any]) -> Override:
    return Override(int(row[0]), row[1], int(row[2]), int(row[3]), bool(row[4]), row[5], row[6])


def _subject(o: Override) -> str:
    return f"{o.txid}:{o.vout}"


def _logged(o: Override) -> dict[str, Any]:
    """An override as the change log records it: everything but the outpoint, which is the subject."""
    return {
        "id": o.id,
        "what": "doxx",
        "entity_id": o.entity_id,
        "present": o.present,
        "made_at": o.made_at,
        "withdrawn_at": o.withdrawn_at,
    }


def _withdraw(conn: sqlite3.Connection, held: Override, at: str) -> str:
    """Withdraw `held` inside the caller's transaction, at the later of `at` and when it was made, so
    a clock that moved back can't make an undo fail (as ADR 0047's rejections): that time."""
    when = max(at, held.made_at)
    conn.execute("UPDATE doxx_override SET withdrawn_at = ? WHERE id = ?", (when, held.id))
    append(
        conn,
        when,
        ("override", _subject(held), _logged(held), _logged(replace(held, withdrawn_at=when))),
        "user",
    )
    return when


def set_override(  # noqa: PLR0913 - the coin, the owner, the answer and the time
    conn: sqlite3.Connection, txid: str, vout: int, entity_id: int, *, present: bool, at: str
) -> int:
    """The user's answer for coin `txid:vout` and `entity_id`: its id. A holding override with the
    other answer is withdrawn first, in the same transaction; one with the same answer refuses it.
    Refused for an owner that doesn't know the user's identity (the user isn't one), checked inside
    the transaction, so a concurrent edit of the owner can't slip one past. A replacement is made when
    the answer it replaces is withdrawn, so the log never has it made before that."""
    if not is_hash(txid) or not 0 <= vout <= MAX_VOUT:
        raise ValueError("an outpoint is a txid and an output index of 32 bits")
    try:
        with transaction(conn):
            row = conn.execute("SELECT knows_identity FROM entity WHERE id = ?", (entity_id,)).fetchone()
            if entity_id == ME or row is None or not row[0]:
                raise OverrideConflict(NOT_IDENTITY)
            held = conn.execute(
                f"SELECT {_COLUMNS} FROM doxx_override"  # noqa: S608 - a fixed column list
                " WHERE txid = ? AND vout = ? AND entity_id = ? AND withdrawn_at IS NULL",
                (txid, vout, entity_id),
            ).fetchone()
            if held is not None:
                old = _override(held)
                if old.present == present:
                    raise OverrideConflict(ALREADY)
                at = _withdraw(conn, old, at)
            new = conn.execute(
                "INSERT INTO doxx_override (txid, vout, entity_id, present, made_at) VALUES (?, ?, ?, ?, ?)",
                (txid, vout, entity_id, int(present), at),
            ).lastrowid
            if new is None:  # pragma: no cover - an INSERT always sets it
                raise AccountsError("that override wasn't stored")
            made = Override(int(new), txid, vout, entity_id, present, at, None)
            append(conn, at, ("override", _subject(made), None, _logged(made)), "user")
    except sqlite3.IntegrityError:
        raise AccountsError("that override wasn't stored") from None
    return made.id


def withdraw_override(conn: sqlite3.Connection, override_id: int, *, at: str) -> None:
    """Undo an override that still holds; refused for one already withdrawn or unknown."""
    try:
        with transaction(conn):
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM doxx_override"  # noqa: S608 - a fixed column list
                " WHERE id = ? AND withdrawn_at IS NULL",
                (override_id,),
            ).fetchone()
            if row is None:
                raise OverrideConflict(NOT_HOLDING)
            _withdraw(conn, _override(row), at)
    except sqlite3.IntegrityError:
        raise AccountsError("that override wasn't withdrawn") from None


def holding(conn: sqlite3.Connection) -> list[Override]:
    """Every override that holds, by id: what the engine applies. One per coin and owner at most, and
    only the user adds them, one at a time."""
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM doxx_override WHERE withdrawn_at IS NULL ORDER BY id"  # noqa: S608
    ).fetchall()
    return [_override(r) for r in rows]
