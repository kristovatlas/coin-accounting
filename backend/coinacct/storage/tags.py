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
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from coinacct.domain.chain import is_hash
from coinacct.domain.keys import refuse_private
from coinacct.storage.accounts import AccountsError
from coinacct.storage.change_log import Origin, address_state, append
from coinacct.storage.db import transaction


class TagConflict(AccountsError):
    """A suggestion accepted after what it rested on changed (a fixed message)."""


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
            if origin == "suggestion" and guard is not None:
                if before is not None:
                    raise TagConflict(
                        "that address was tagged since it was suggested: reload the transaction"
                    )
                _check(conn, guard)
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


def mixing_txids(conn: sqlite3.Connection) -> frozenset[str]:
    """Every txid flagged mixing, in one read (`mixing` reads one)."""
    return frozenset(str(t) for (t,) in conn.execute("SELECT txid FROM tx_flag WHERE mixing = 1"))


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
