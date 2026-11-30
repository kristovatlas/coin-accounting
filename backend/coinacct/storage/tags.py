"""Tags from the graph: whose an address is, and whether a transaction is a mix (PLAN §2, §4;
THREAT_MODEL T-408, T-504).

Each change is written together with a `change_log` row, in one transaction, so the log can't miss
an edit or record one that didn't happen. The log is append-only: the schema refuses any update or
delete (`migrations/m0006_tags`) and any insert that would replace a row or take an id below 1
(`m0007_change_log_ids`, `m0008_change_log_positive_ids`, `m0009_change_log_no_replace`). Each row
names what made the change (`m0010_change_log_origin`); `heuristic` only on a mixing flag.

An address text passed in must already be checked against the script and the chain (`services.tags`
does it); this module only refuses private keys, whoever calls.

- `tag_address` sets an address's owner, tax account, label and wallet clients. An address not yet in
  the user DB is added (`source` 'manual'); the schema's own rules still hold: the user's address
  belongs to exactly one self-custody account, anyone else's to none, and an address a descriptor
  derives changes owner only with its descriptor.
- `set_mixing` sets or clears a transaction's mixing flag, as the user's choice.
- `reject_cospend` remembers the user's answer "this address is not that owner's" to a co-spend
  suggestion, and `withdraw_rejection` undoes it (ADR 0047, `migrations/m0016_suggestion_rejections`).
  Both are logged as kind `suggestion_rejection`, origin `user`, with the bare script as the subject.
  An accepted suggestion is refused for an owner with a holding rejection; tagging an address by hand
  as an owner's withdraws a holding rejection of that owner, in the same transaction.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from coinacct.domain.chain import is_hash
from coinacct.domain.keys import refuse_private
from coinacct.storage.accounts import AccountsError
from coinacct.storage.change_log import Origin, address_state, append
from coinacct.storage.db import transaction


class TagConflict(AccountsError):
    """A suggestion accepted after what it rested on changed (a fixed message)."""


REJECTED: Final = "you rejected that owner for that address: undo the rejection first"
HOLDS: Final = "you already rejected that owner for that address"
NOT_HOLDING: Final = "that rejection no longer holds: reload"
TAGGED_SINCE: Final = "that address was tagged since it was suggested: reload the transaction"


@dataclass(frozen=True, slots=True)
class Rejection:
    """A rejected suggestion (ADR 0047): `script_hex` is not `entity_id`'s, answered from `source_txid`."""

    id: int
    kind: Literal["cospend"]
    script_hex: str
    entity_id: int
    source_txid: str
    rejected_at: str
    withdrawn_at: str | None  # None while it holds


@dataclass(frozen=True, slots=True)
class SuggestionGuard:
    """What a co-spend suggestion rested on (`doxx.cospend`, T-504), checked again inside the write's
    own transaction: the transaction not queued for review and still cached in its block, which a
    reorg undoes (T-207, T-506), so a suggestion from an orphaned transaction is refused; its mixing
    flag; and the owner and account of every other input (none for one not recorded), as they were
    when the suggestion was computed, so a retag of any of them meanwhile refuses it. A transaction
    the graph read but couldn't cache (the tip moved meanwhile) is refused too: reading it again
    caches it."""

    txid: str
    blockhash: str
    mixing: bool | None
    anchors: tuple[tuple[str, int | None, int | None], ...]  # (script, entity id, account): None, unrecorded


@dataclass(frozen=True, slots=True)
class Change:
    id: int
    at: str
    kind: str
    subject: str
    before: dict[str, Any] | None
    after: dict[str, Any]
    origin: Origin | None  # what made the change (m0010); None for rows logged before it was recorded


def tag_address(  # noqa: PLR0913 - the address, its owner and account, label, clients and the time
    conn: sqlite3.Connection,
    script_hex: str,
    *,
    text: str | None,
    entity_id: int,
    tax_account_id: int | None,
    label: str,
    client_ids: Sequence[int],
    at: str,
    origin: Literal["user", "suggestion"] = "user",
    guard: SuggestionGuard | None = None,
) -> bool:
    """Set whose `script_hex` is. Returns True if the address was new to the user DB. A change that
    changes nothing is not logged. `origin` "suggestion" is an accepted co-spend suggestion
    (`doxx.cospend`, T-504), with the `guard` it rested on: it only ever adds an address new to the
    user DB, and only while the guard still holds, so a suggestion made before an edit (an address
    tagged since, the transaction flagged as mixing, a co-spent input retagged) is refused, never
    applied over it."""
    if origin == "suggestion" and guard is None:
        raise ValueError("an accepted suggestion needs what it rested on")
    refuse_private(label)  # a backstop: no private key reaches the DB, whoever calls (T-703)
    if text is not None:
        refuse_private(text)
    clients = sorted(set(client_ids))
    try:
        with transaction(conn):
            before = address_state(conn, script_hex)
            _rejections(conn, script_hex, entity_id, before=before, guard=guard, at=at)
            after: dict[str, Any] = {
                "entity_id": entity_id,
                "tax_account_id": tax_account_id,
                "label": label,
                # a text given is the checked one (`services.tags`): it replaces whatever was stored,
                # so a text stored before the check (#207) can be corrected; none given keeps it
                "text": text if text is not None or before is None else before["text"],
                "source": "manual" if before is None else before["source"],
                "client_ids": clients,
            }
            if before == after:
                return False
            if before is None:
                conn.execute(
                    "INSERT INTO address (script_hex, text, entity_id, tax_account_id, label, source)"
                    " VALUES (?, ?, ?, ?, ?, 'manual')",
                    (script_hex, text, entity_id, tax_account_id, label),
                )
            else:
                if (before["entity_id"], before["tax_account_id"]) != (entity_id, tax_account_id):
                    conn.execute(
                        "UPDATE address SET entity_id = ?, tax_account_id = ? WHERE script_hex = ?",
                        (entity_id, tax_account_id, script_hex),
                    )
                if before["label"] != label:
                    conn.execute("UPDATE address SET label = ? WHERE script_hex = ?", (label, script_hex))
                if before["text"] != after["text"]:
                    conn.execute(
                        "UPDATE address SET text = ? WHERE script_hex = ?", (after["text"], script_hex)
                    )
                conn.execute("DELETE FROM address_client WHERE script_hex = ?", (script_hex,))
            conn.executemany(
                "INSERT INTO address_client (script_hex, client_id) VALUES (?, ?)",
                [(script_hex, c) for c in clients],
            )
            append(conn, at, ("address_tag", script_hex, before, after), origin)
    except sqlite3.IntegrityError:
        raise AccountsError(
            "that tag (an unknown owner, account or client; the user's address needs one self-custody"
            " account, anyone else's none; a descriptor's address changes owner only with its descriptor)"
        ) from None
    return before is None


def _rejections(  # noqa: PLR0913 - the tag being written and what it rests on
    conn: sqlite3.Connection,
    script_hex: str,
    entity_id: int,
    *,
    before: dict[str, Any] | None,
    guard: SuggestionGuard | None,
    at: str,
) -> None:
    """Inside a tag's transaction: an accepted suggestion (`guard` given) is refused if the address was
    tagged since, what it rested on changed, or its owner was rejected; a tag by hand as `entity_id`'s
    withdraws a holding rejection saying the address isn't (ADR 0047), so the two never disagree."""
    if guard is not None:
        if before is not None:
            raise TagConflict(TAGGED_SINCE)
        _check(conn, guard)
        if _holding(conn, script_hex, entity_id) is not None:
            raise TagConflict(REJECTED)
        return
    held = _holding(conn, script_hex, entity_id)
    if held is not None:
        _withdraw(conn, held, at)


def _check(conn: sqlite3.Connection, guard: SuggestionGuard) -> None:
    """Refuse unless the guard still holds, read inside the caller's transaction."""
    if conn.execute("SELECT 1 FROM review_queue WHERE txid = ?", (guard.txid,)).fetchone() is not None:
        raise TagConflict("that transaction waits for review after a reorg: nothing from it is suggested")
    cached = conn.execute(
        "SELECT 1 FROM tx_cache WHERE txid = ? AND blockhash = ?", (guard.txid, guard.blockhash)
    ).fetchone()
    if cached is None:
        raise TagConflict("that transaction's block is no longer known: reload the transaction")
    if mixing(conn, guard.txid) != guard.mixing:
        raise TagConflict("what that suggestion rested on changed since: reload the transaction")
    for script, entity, account in guard.anchors:
        now = address_state(conn, script)
        owner = (None, None) if now is None else (now["entity_id"], now["tax_account_id"])
        if owner != (entity, account):
            raise TagConflict("what that suggestion rested on changed since: reload the transaction")


def set_mixing(conn: sqlite3.Connection, txid: str, mixing: bool, *, at: str) -> None:
    """The user's mixing flag for `txid`. Setting the value it already has is not logged."""
    if not is_hash(txid):
        raise ValueError("a txid is 64 lowercase hex digits")
    with transaction(conn):
        row = conn.execute("SELECT mixing, source FROM tx_flag WHERE txid = ?", (txid,)).fetchone()
        before = None if row is None else {"mixing": bool(row[0]), "source": row[1]}
        after = {"mixing": mixing, "source": "user"}
        if before == after:
            return
        conn.execute(
            "INSERT INTO tx_flag (txid, mixing, source) VALUES (?, ?, 'user')"
            " ON CONFLICT (txid) DO UPDATE SET mixing = excluded.mixing, source = 'user'",
            (txid, int(mixing)),
        )
        append(conn, at, ("tx_flag", txid, before, after), "user")


def mixing(conn: sqlite3.Connection, txid: str) -> bool | None:
    """The mixing flag of `txid`, or None if nobody has set one."""
    row = conn.execute("SELECT mixing FROM tx_flag WHERE txid = ?", (txid,)).fetchone()
    return None if row is None else bool(row[0])


def flags(conn: sqlite3.Connection) -> dict[str, bool]:
    """Every transaction's mixing flag that someone set, in one read: True mixing, False not mixing."""
    return {str(t): bool(m) for t, m in conn.execute("SELECT txid, mixing FROM tx_flag")}


def changes(conn: sqlite3.Connection, of: tuple[str, str] | None = None) -> list[Change]:
    """The change log, oldest first; or one `(kind, subject)`'s. The kind matters: a 32-byte script
    and a txid look alike."""
    sql = "SELECT id, at, kind, subject, before, after, origin FROM change_log"
    where = "" if of is None else " WHERE kind = ? AND subject = ?"
    rows = conn.execute(sql + where + " ORDER BY id", () if of is None else of).fetchall()
    return [
        Change(i, a, k, s, None if b is None else json.loads(b), json.loads(af), o)
        for i, a, k, s, b, af, o in rows
    ]


_REJECTION_COLUMNS: Final = "id, kind, script_hex, entity_id, source_txid, rejected_at, withdrawn_at"


def _rejection(row: Sequence[Any]) -> Rejection:
    return Rejection(int(row[0]), row[1], row[2], int(row[3]), row[4], row[5], row[6])


def _logged(r: Rejection) -> dict[str, Any]:
    """A rejection as the change log records it: everything but the script, which is the subject."""
    return {
        "id": r.id,
        "kind": r.kind,
        "entity_id": r.entity_id,
        "source_txid": r.source_txid,
        "rejected_at": r.rejected_at,
        "withdrawn_at": r.withdrawn_at,
    }


def _holding(conn: sqlite3.Connection, script_hex: str, entity_id: int) -> Rejection | None:
    row = conn.execute(
        f"SELECT {_REJECTION_COLUMNS} FROM suggestion_rejection"  # noqa: S608 - a fixed column list
        " WHERE kind = 'cospend' AND script_hex = ? AND entity_id = ? AND withdrawn_at IS NULL",
        (script_hex, entity_id),
    ).fetchone()
    return None if row is None else _rejection(row)


def _withdraw(conn: sqlite3.Connection, held: Rejection, at: str) -> None:
    """Withdraw `held` inside the caller's transaction, at the later of `at` and when it was made, so
    a clock that moved back can't make an undo fail (ADR 0047)."""
    when = max(at, held.rejected_at)
    conn.execute("UPDATE suggestion_rejection SET withdrawn_at = ? WHERE id = ?", (when, held.id))
    after = _logged(dataclasses.replace(held, withdrawn_at=when))
    append(conn, when, ("suggestion_rejection", held.script_hex, _logged(held), after), "user")


def reject_cospend(
    conn: sqlite3.Connection, script_hex: str, entity_id: int, *, guard: SuggestionGuard, at: str
) -> int:
    """Remember that `script_hex`, co-spent in `guard.txid`, is not `entity_id`'s (ADR 0047): its id.
    Refused, inside the write's transaction, if that rejection already holds, if the address was
    recorded since, or if what the suggestion rested on changed (`SuggestionGuard`), so a stale panel
    can't store one. The caller checks that `entity_id` is one of the suggestion's candidates, which the
    guard's unchanged anchors keep so."""
    try:
        with transaction(conn):
            if _holding(conn, script_hex, entity_id) is not None:
                raise TagConflict(HOLDS)
            if address_state(conn, script_hex) is not None:
                raise TagConflict(TAGGED_SINCE)
            _check(conn, guard)
            new = conn.execute(
                "INSERT INTO suggestion_rejection (kind, script_hex, entity_id, source_txid, rejected_at)"
                " VALUES ('cospend', ?, ?, ?, ?)",
                (script_hex, entity_id, guard.txid, at),
            ).lastrowid
            if new is None:  # pragma: no cover - an INSERT always sets it
                raise AccountsError("that rejection wasn't stored")
            made = Rejection(int(new), "cospend", script_hex, entity_id, guard.txid, at, None)
            append(conn, at, ("suggestion_rejection", script_hex, None, _logged(made)), "user")
    except sqlite3.IntegrityError:
        raise AccountsError("that rejection (an unknown owner, or a malformed address or time)") from None
    return made.id


def withdraw_rejection(conn: sqlite3.Connection, rejection_id: int, *, at: str) -> None:
    """Undo a rejection that still holds (ADR 0047); refused for one already withdrawn or unknown."""
    with transaction(conn):
        row = conn.execute(
            f"SELECT {_REJECTION_COLUMNS} FROM suggestion_rejection"  # noqa: S608 - a fixed column list
            " WHERE id = ? AND withdrawn_at IS NULL",
            (rejection_id,),
        ).fetchone()
        if row is None:
            raise TagConflict(NOT_HOLDING)
        _withdraw(conn, _rejection(row), at)


def holding_rejections(conn: sqlite3.Connection, scripts: Sequence[str], limit: int) -> list[Rejection]:
    """The co-spend rejections that hold for `scripts`, by id: at most `limit` + 1, so a caller can
    tell a list past its limit from one at it (T-205)."""
    rows = conn.execute(
        f"SELECT {_REJECTION_COLUMNS} FROM suggestion_rejection"  # noqa: S608 - a fixed column list
        " WHERE kind = 'cospend' AND withdrawn_at IS NULL"
        " AND script_hex IN (SELECT value FROM json_each(?)) ORDER BY id LIMIT ?",
        (json.dumps(sorted(set(scripts))), limit + 1),
    ).fetchall()
    return [_rejection(r) for r in rows]


def rejections_page(conn: sqlite3.Connection, after_id: int, limit: int) -> list[Rejection]:
    """Every holding rejection with an id above `after_id`, by id: at most `limit` + 1 (T-205)."""
    rows = conn.execute(
        f"SELECT {_REJECTION_COLUMNS} FROM suggestion_rejection"  # noqa: S608 - a fixed column list
        " WHERE withdrawn_at IS NULL AND id > ? ORDER BY id LIMIT ?",
        (after_id, limit + 1),
    ).fetchall()
    return [_rejection(r) for r in rows]


def address_history(conn: sqlite3.Connection, script_hex: str) -> list[Change]:
    """An address's change log, oldest first: its tags and its suggestion rejections (ADR 0047), so a
    withdrawn rejection stays visible."""
    rows = conn.execute(
        "SELECT id, at, kind, subject, before, after, origin FROM change_log"
        " WHERE kind IN ('address_tag', 'suggestion_rejection') AND subject = ? ORDER BY id",
        (script_hex,),
    ).fetchall()
    return [
        Change(i, a, k, s, None if b is None else json.loads(b), json.loads(af), o)
        for i, a, k, s, b, af, o in rows
    ]
