"""The user's block time overrides (PLAN §2 `block_time_override`, §7; ADR 0046 §6; THREAT_MODEL
T-501, T-503; `migrations/m0020_block_time_overrides`).

A block's time can be off by about two hours, so the user may give a confirmed transaction the time
an exchange (or their own record) gives it. The override sets the transaction's tax date and where its
ordering moment starts (ADR 0046 §1); the factual checks keep the block time (§2). It is set against
the block the transaction is cached in, within two hours either side of that block's time (§6), checked
here inside the write's transaction; the ledger and the engine check the range again on every run, and
an override whose transaction has since moved to another block blocks until the user reviews it.

Overrides persist: none is deleted, and changing one withdraws the old one in the same transaction as
the new one goes in. Each override and withdrawal is logged in the same transaction, as kind `override`,
origin `user`, with the txid as the subject and `what` `block_time`.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from coinacct.domain.chain import is_hash
from coinacct.storage.accounts import AccountsError
from coinacct.storage.chain_cache import cached_txs
from coinacct.storage.change_log import append
from coinacct.storage.db import DbError, transaction
from coinacct.storage.tracing import TracingError

RANGE: Final = timedelta(hours=2)  # either side of the block time (ADR 0046 §6, ADR 0041 §1's drift)
NOT_CACHED: Final = "that transaction isn't in the chain cache, confirmed in one block: sync first"
OUT_OF_RANGE: Final = "a block time override is within two hours of the block's own time"
UNCHANGED: Final = "that transaction already has that time"
NOT_HOLDING: Final = "that override no longer holds: reload"
CACHE_DAMAGED: Final = (
    "%d block time override(s): the cached transaction is damaged (T-408); remove the user DB's cache"
)

log = logging.getLogger(__name__)


class BlockTimeConflict(AccountsError):
    """An override refused because of what the user DB holds now (a fixed message)."""


@dataclass(frozen=True, slots=True)
class BlockTime:
    id: int
    txid: str
    blockhash: str  # the block it was set against
    at: datetime  # timezone-aware UTC, whole seconds
    made_at: str
    withdrawn_at: str | None  # None while it holds


_COLUMNS: Final = "id, txid, blockhash, at, made_at, withdrawn_at"


def _text(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="seconds")


DAMAGED: Final = "a stored block time override is damaged (T-408): restore the user DB from a backup"


def _row(row: Sequence[Any]) -> BlockTime:
    """A stored override, checked as a write would take it (T-408): every time a real, timezone-aware
    moment, in whole seconds for its own; anything else is refused with the remedy."""
    try:
        at = datetime.fromisoformat(row[3])
        for t in (row[4], row[5]):
            if t is not None and datetime.fromisoformat(t).tzinfo is None:
                raise ValueError
    except (TypeError, ValueError):
        raise TracingError(DAMAGED) from None
    if at.tzinfo is None or at.microsecond or not is_hash(row[1]) or not is_hash(row[2]):
        raise TracingError(DAMAGED)
    return BlockTime(int(row[0]), row[1], row[2], at, row[4], row[5])


def _logged(o: BlockTime) -> dict[str, Any]:
    """An override as the change log records it: everything but the txid, which is the subject."""
    return {
        "id": o.id,
        "what": "block_time",
        "blockhash": o.blockhash,
        "at": _text(o.at),
        "made_at": o.made_at,
        "withdrawn_at": o.withdrawn_at,
    }


def in_range(at: datetime, block_time: datetime) -> bool:
    """Whether `at` is within two hours either side of `block_time` (ADR 0046 §6)."""
    return abs(at - block_time) <= RANGE


def applies(o: BlockTime, blockhash: str | None, block_time: datetime) -> bool:
    """Whether override `o` applies to a cached copy of its transaction in block `blockhash` at
    `block_time`: set against that block, and within range of its time (ADR 0046 §6). The one rule the
    ledger and the overrides' listing share; otherwise it is stale and the ledger blocks."""
    return o.blockhash == blockhash and in_range(o.at, block_time)


# why an override doesn't apply to its transaction's cached copy (#479): it is in another block now (a
# reorg moved it; the ledger blocks a report that uses it, `override_stale`), out of range of the block's
# time (the same), not cached (nothing to place: sync first), or its cached copy is damaged
NotApplying = Literal["moved", "out_of_range", "not_cached", "cache_damaged"]


@dataclass(frozen=True, slots=True)
class Held:
    """An override that holds, with what the chain cache says of it now (#479): the cached block's time
    of its transaction (the copy it was set against, else the one confirmed copy there is; None when
    there is none to show), and why it doesn't apply there (None: it applies)."""

    override: BlockTime
    block_time: datetime | None
    not_applying: NotApplying | None

    @property
    def applies(self) -> bool:
        return self.not_applying is None


def held(conn: sqlite3.Connection) -> list[Held]:
    """Every override that holds, by id, each with its transaction's cached block time and why it doesn't
    apply there, if it doesn't; read in the caller's snapshot. A damaged cached copy is reported on its
    override only, never refusing the whole list, so every override can still be withdrawn (T-408); a
    damaged override row is still refused, as `holding` does."""
    out: list[Held] = []
    damages = 0
    for o in holding(conn):
        try:
            copies = cached_txs(conn, o.txid)
        except DbError:
            damaged = True
        else:  # a cached copy is confirmed, and always has a block time (the ledger's rule)
            damaged = any(tx.blockhash is None or tx.block_time is None for tx in copies)
        if damaged:
            damages += 1
            out.append(Held(o, None, "cache_damaged"))
            continue
        mine = [tx for tx in copies if tx.blockhash == o.blockhash]
        if not copies:
            out.append(Held(o, None, "not_cached"))
        elif not mine:
            other = datetime.fromtimestamp(int(copies[0].block_time or 0), UTC) if len(copies) == 1 else None
            out.append(Held(o, other, "moved"))
        else:
            block_time = datetime.fromtimestamp(int(mine[0].block_time or 0), UTC)
            # the shared rule (#593): set against this block (it is), and within range of its time
            out.append(
                Held(o, block_time, None if applies(o, mine[0].blockhash, block_time) else "out_of_range")
            )
    if damages:  # once per listing (#593), fixed but for the count: no txid in the log (T-403)
        log.warning(CACHE_DAMAGED, damages)
    return out


def _withdraw(conn: sqlite3.Connection, held: BlockTime, at: str) -> str:
    """Withdraw `held` inside the caller's transaction, at the later of `at` and when it was made, so a
    clock that moved back can't make an undo fail: that time."""
    when = max(at, held.made_at)
    conn.execute("UPDATE block_time_override SET withdrawn_at = ? WHERE id = ?", (when, held.id))
    append(
        conn, when, ("override", held.txid, _logged(held), _logged(replace(held, withdrawn_at=when))), "user"
    )
    return when


def set_block_time(conn: sqlite3.Connection, txid: str, at: datetime, *, made_at: str) -> int:
    """Give confirmed transaction `txid` the time `at` in place of its block's: the override's id.
    Refused unless the transaction is cached, confirmed, in exactly one block, and `at` (timezone-aware,
    whole seconds) is within two hours of that block's time; checked inside the transaction. A holding
    override is withdrawn first; one with the same time and block refuses it."""
    if not is_hash(txid):
        raise ValueError("a txid is 64 hex characters")
    if at.tzinfo is None or at.microsecond:
        raise ValueError("an override is a timezone-aware time, in whole seconds")
    try:
        with transaction(conn):
            copies = [
                tx for tx in cached_txs(conn, txid) if tx.blockhash is not None and tx.block_time is not None
            ]
            if len(copies) != 1:
                raise BlockTimeConflict(NOT_CACHED)
            [tx] = copies
            blockhash, block_time = str(tx.blockhash), datetime.fromtimestamp(int(tx.block_time or 0), UTC)
            if not in_range(at, block_time):
                raise BlockTimeConflict(OUT_OF_RANGE)
            held = conn.execute(
                f"SELECT {_COLUMNS} FROM block_time_override"  # noqa: S608 - a fixed column list
                " WHERE txid = ? AND withdrawn_at IS NULL",
                (txid,),
            ).fetchone()
            if held is not None:
                old = _row(held)
                if (old.at, old.blockhash) == (at, blockhash):
                    raise BlockTimeConflict(UNCHANGED)
                made_at = _withdraw(conn, old, made_at)
            new = conn.execute(
                "INSERT INTO block_time_override (txid, blockhash, at, made_at) VALUES (?, ?, ?, ?)",
                (txid, blockhash, _text(at), made_at),
            ).lastrowid
            if new is None:  # pragma: no cover - an INSERT always sets it
                raise AccountsError("that override wasn't stored")
            made = BlockTime(int(new), txid, blockhash, at.astimezone(UTC), made_at, None)
            append(conn, made_at, ("override", txid, None, _logged(made)), "user")
    except sqlite3.IntegrityError:
        raise AccountsError("that override wasn't stored") from None
    return made.id


def withdraw_block_time(conn: sqlite3.Connection, override_id: int, *, at: str) -> None:
    """Undo an override that still holds; refused for one already withdrawn or unknown."""
    try:
        with transaction(conn):
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM block_time_override"  # noqa: S608 - a fixed column list
                " WHERE id = ? AND withdrawn_at IS NULL",
                (override_id,),
            ).fetchone()
            if row is None:
                raise BlockTimeConflict(NOT_HOLDING)
            _withdraw(conn, _row(row), at)
    except sqlite3.IntegrityError:
        raise AccountsError("that override wasn't withdrawn") from None


def holding(conn: sqlite3.Connection) -> list[BlockTime]:
    """Every override that holds, by id: one per transaction at most."""
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM block_time_override WHERE withdrawn_at IS NULL ORDER BY id"  # noqa: S608
    ).fetchall()
    return [_row(r) for r in rows]
