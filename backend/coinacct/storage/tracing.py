"""Coin tracing's records in the user DB: wallet tracking starts and lot links (ADR 0041 §1, §4, §5;
PLAN §2 `lot_link`; THREAT_MODEL T-408, T-509).

Every set, replacement and removal is written together with a `change_log` row (kinds `tracking_start`
and `lot_link`), in one transaction, so the log can't miss an edit or record one that didn't happen. The
app-set times are the log's: the caller passes the moment of the write as `at` (`change_log.now()`), as
for every other writer, and it is stored with the row (`entered_at`, `linked_at`).

- **A tracking start** (ADR 0041 §4) is a self-custody account's UTC moment from which every coin sent to
  it from outside is recorded. It is never later than when it is entered (`at`, to the second), nor
  before the genesis block. Setting another replaces it whole, one log row with before and after; an
  entry is never dated before the one it replaces. Clearing it removes it, logged.
- **A link** (ADR 0041 §1) puts `sats` of an arrival event's lots on the wallet output `txid:vout`. An
  arrival is an acquisition into a self-custody account or a withdrawal into one. Checked here, without
  the chain: the output is well formed, the event's links name one transaction's outputs, each once, and
  hold no more than the sats that arrived (a buy's or withdrawal's less its fee). A link is added or
  removed; changing one is a removal and an add, each logged. **Not checked here, since they need the
  chain cache:** that the output exists and is the account's, that its value holds the links, that the
  event's own txid is the output's, and the two-hour allowance. Those block the report until corrected
  (ADR 0041 §1), in `services/` and the engine.
- A linked event can't be removed, or stop being an arrival into its wallet with sats enough for its
  links, until its links are removed (`storage.events`, and the schema's triggers).
- **Reads** check each row as a write would (T-408): a damaged one is refused with the remedy, never
  half-used.

PLAN §2's whole-wallet FIFO setting isn't built here: the engine doesn't support it yet (ADR 0041 §5).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from coinacct.domain.chain import MAX_SATS, is_hash
from coinacct.storage import events as ev
from coinacct.storage.change_log import Origin, append
from coinacct.storage.db import transaction

type LinkSource = Literal["record", "user"]
MAX_VOUT: Final = 2**32 - 1  # an output index is a 32-bit unsigned number in a transaction
_SOURCES: Final = frozenset({"record", "user"})
_DAMAGED: Final = "a stored tracking record is damaged (T-408): restore the user DB from a backup"


class TracingError(ValueError):
    """A tracking start or link the user DB can't hold. The message names the field, never a value."""


@dataclass(frozen=True, slots=True)
class TrackingStart:
    start: datetime  # from when every coin sent to the wallet from outside is recorded
    entered_at: datetime  # when the app recorded it


@dataclass(frozen=True, slots=True)
class Link:
    """`sats` of an arrival event's lots are on output `vout` of `txid`; `source`: proposed from a record
    that names the transaction (and confirmed), or the user's own."""

    txid: str
    vout: int
    sats: int
    source: LinkSource = "user"

    @property
    def outpoint(self) -> str:
        return f"{self.txid}:{self.vout}"


@dataclass(frozen=True, slots=True)
class Linked:
    link: Link
    linked_at: datetime  # when the app recorded it


def set_tracking_start(
    conn: sqlite3.Connection, account: int, start: datetime, *, at: str, origin: Origin = "user"
) -> None:
    """Set self-custody account `account`'s tracking start to `start` (timezone-aware), entered at `at`;
    it replaces any earlier one. The same start again is not logged."""
    recorded = ev.log_time(at)
    stamp = _moment(start, "the tracking start")
    if start.astimezone(UTC).date() < ev.GENESIS:
        raise TracingError("the tracking start is no earlier than the genesis block")
    if start.replace(microsecond=0) > recorded:  # at the log's precision, as a choice of lots
        raise TracingError("the tracking start can't be later than when it is entered")
    entered = recorded.astimezone(UTC).isoformat()
    with _refusals(), transaction(conn):
        _self_custody(conn, account)
        before = tracking_start(conn, account)
        if before is not None and before.start == start:
            return
        if before is not None and recorded < before.entered_at:
            raise TracingError("a tracking start can't be entered before the one it replaces")
        conn.execute("DELETE FROM tracking_start WHERE tax_account_id = ?", (account,))
        conn.execute(
            "INSERT INTO tracking_start (tax_account_id, start, entered_at) VALUES (?, ?, ?)",
            (account, stamp, entered),
        )
        after = {"start": stamp, "entered_at": entered}
        append(conn, at, ("tracking_start", str(account), _start_state(before), after), origin)


def clear_tracking_start(conn: sqlite3.Connection, account: int, *, at: str, origin: Origin = "user") -> None:
    """Remove account `account`'s tracking start, logged; nothing to remove logs nothing."""
    ev.log_time(at)
    with _refusals(), transaction(conn):
        _account_id(account)
        before = tracking_start(conn, account)
        if before is None:
            return
        conn.execute("DELETE FROM tracking_start WHERE tax_account_id = ?", (account,))
        append(conn, at, ("tracking_start", str(account), _start_state(before), None), origin)


def tracking_start(conn: sqlite3.Connection, account: int) -> TrackingStart | None:
    """Account `account`'s tracking start, checked; None if it has none."""
    _account_id(account)
    row = conn.execute(
        "SELECT t.start, t.entered_at, a.kind FROM tracking_start t JOIN tax_account a"
        " ON a.id = t.tax_account_id WHERE t.tax_account_id = ?",
        (account,),
    ).fetchone()
    return None if row is None else _stored_start(row)


def tracking_starts(conn: sqlite3.Connection) -> dict[int, TrackingStart]:
    """Every tracking start, by account id, checked."""
    rows = conn.execute(
        "SELECT t.tax_account_id, t.start, t.entered_at, a.kind FROM tracking_start t"
        " LEFT JOIN tax_account a ON a.id = t.tax_account_id ORDER BY t.tax_account_id"
    ).fetchall()
    return {r[0]: _stored_start(r[1:]) for r in rows}


def add_link(
    conn: sqlite3.Connection, event_id: int, link: Link, *, at: str, origin: Origin = "user"
) -> None:
    """Link output `link.outpoint` to arrival event `event_id`, with `link.sats` of its lots, logged."""
    _check_link(link)
    recorded = ev.log_time(at)
    linked_at = recorded.astimezone(UTC).isoformat()
    with _refusals(), transaction(conn):
        event = ev.read_event(conn, event_id)
        wallet = _arrival_wallet(event)
        if wallet is None or _account_kind(conn, wallet) != "self_custody":
            raise TracingError("only an arrival into a self-custody account links an output")
        held = links(conn, event_id)
        if any((h.link.txid, h.link.vout) == (link.txid, link.vout) for h in held):
            raise TracingError("an event links an output once: remove the link first")
        if any(h.link.txid != link.txid for h in held):
            raise TracingError("an event's links name the outputs of one transaction")
        if sum(h.link.sats for h in held) + link.sats > event.sats - event.fee_sats:
            raise TracingError("an event's links hold no more sats than arrived")
        conn.execute(
            "INSERT INTO lot_link (event_id, txid, vout, sats, linked_at, source) VALUES (?, ?, ?, ?, ?, ?)",
            (event_id, link.txid, link.vout, link.sats, linked_at, link.source),
        )
        append(conn, at, ("lot_link", _subject(event_id, link), None, _link_state(link, linked_at)), origin)


def remove_link(  # noqa: PLR0913 - the event, its output, and the log's time and origin
    conn: sqlite3.Connection, event_id: int, txid: str, vout: int, *, at: str, origin: Origin = "user"
) -> None:
    """Remove event `event_id`'s link to output `txid:vout`, logged."""
    ev.log_time(at)
    with _refusals(), transaction(conn):
        ev.read_event(conn, event_id)
        held = {(h.link.txid, h.link.vout): h for h in links(conn, event_id)}
        before = held.get((txid, vout))
        if before is None:
            raise TracingError("the event doesn't link that output")
        conn.execute(
            "DELETE FROM lot_link WHERE event_id = ? AND txid = ? AND vout = ?", (event_id, txid, vout)
        )
        state = _link_state(before.link, before.linked_at.isoformat())
        append(conn, at, ("lot_link", _subject(event_id, before.link), state, None), origin)


def links(conn: sqlite3.Connection, event_id: int) -> tuple[Linked, ...]:
    """Event `event_id`'s links, by output, checked; `()` if none."""
    rows = conn.execute(
        "SELECT txid, vout, sats, linked_at, source FROM lot_link WHERE event_id = ? ORDER BY txid, vout",
        (event_id,),
    ).fetchall()
    if not rows:
        return ()
    with _damaged():
        event = ev.read_event(conn, event_id)
        wallet = _arrival_wallet(event)
        return _stored_links(event, None if wallet is None else _account_kind(conn, wallet), rows)


def all_links(
    conn: sqlite3.Connection, stored: Sequence[ev.Stored] | None = None
) -> dict[int, tuple[Linked, ...]]:
    """Every link, by event id, in one query, checked as `links` checks them. `stored` must be every
    event, read in the same snapshot (`events.events`): a link of an event missing from it is refused as
    damage. Without it they are read here, which needs a read transaction."""
    rows: dict[int, list[tuple[Any, ...]]] = {}
    for event_id, *row in conn.execute(
        "SELECT event_id, txid, vout, sats, linked_at, source FROM lot_link ORDER BY event_id, txid, vout"
    ):
        rows.setdefault(event_id, []).append(tuple(row))
    if not rows:
        return {}
    known = {s.id: s.event for s in (ev.events(conn) if stored is None else stored)}
    kinds = dict(conn.execute("SELECT id, kind FROM tax_account").fetchall())
    with _damaged():
        out = {}
        for event_id, held in rows.items():
            if event_id not in known:
                raise TracingError(_DAMAGED)
            wallet = _arrival_wallet(known[event_id])
            out[event_id] = _stored_links(known[event_id], kinds.get(wallet), held)
        return out


def _arrival_wallet(event: ev.Event) -> int | None:
    """The account an arrival event's lots arrive in: an acquisition's own, a withdrawal's destination;
    None for any other event."""
    if event.kind in ev.ACQUISITIONS:
        return event.account
    return event.to if event.kind == "withdrawal" else None


def _stored_links(
    event: ev.Event, wallet_kind: object, rows: Sequence[tuple[Any, ...]]
) -> tuple[Linked, ...]:
    """One event's stored links, held to `add_link`'s rules."""
    if wallet_kind != "self_custody":
        raise TracingError(_DAMAGED)
    out = []
    for txid, vout, sats, linked_at, source in rows:
        link = Link(txid, vout, sats, source)
        _check_link(link)
        out.append(Linked(link, _stored_moment(linked_at)))
    if len({h.link.txid for h in out}) != 1 or len({(h.link.txid, h.link.vout) for h in out}) != len(out):
        raise TracingError(_DAMAGED)
    if sum(h.link.sats for h in out) > event.sats - event.fee_sats:
        raise TracingError(_DAMAGED)
    return tuple(out)


def _stored_start(row: Sequence[Any]) -> TrackingStart:
    start, entered_at, kind = row
    with _damaged():
        if kind != "self_custody":
            raise TracingError(_DAMAGED)
        out = TrackingStart(_stored_moment(start), _stored_moment(entered_at))
        if out.start.replace(microsecond=0) > out.entered_at:
            raise TracingError(_DAMAGED)
        return out


def _stored_moment(value: object) -> datetime:
    """A stored UTC moment, written as the module writes one, from the genesis block on."""
    if not isinstance(value, str):
        raise TracingError(_DAMAGED)
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() != timedelta(0) or moment.isoformat() != value or moment.date() < ev.GENESIS:
        raise TracingError(_DAMAGED)
    return moment


def _check_link(link: object) -> None:
    if not isinstance(link, Link):
        raise TracingError("a link is a Link")
    if not is_hash(link.txid):
        raise TracingError("a txid is 64 lowercase hex digits")
    if isinstance(link.vout, bool) or not isinstance(link.vout, int) or not 0 <= link.vout <= MAX_VOUT:
        raise TracingError("an output index is a whole number from 0")
    if isinstance(link.sats, bool) or not isinstance(link.sats, int) or not 0 < link.sats <= MAX_SATS:
        raise TracingError("a link's sats are whole sats, more than none and no more than the supply")
    if link.source not in _SOURCES:
        raise TracingError("a link comes from a record or the user")


def _account_id(account: object) -> None:
    if isinstance(account, bool) or not isinstance(account, int):
        raise TracingError("an account id is an integer")


def _account_kind(conn: sqlite3.Connection, account: int) -> str | None:
    row = conn.execute("SELECT kind FROM tax_account WHERE id = ?", (account,)).fetchone()
    return None if row is None else str(row[0])


def _self_custody(conn: sqlite3.Connection, account: int) -> None:
    _account_id(account)
    kind = _account_kind(conn, account)
    if kind is None:
        raise TracingError("no such account")
    if kind != "self_custody":
        raise TracingError("only a self-custody account has a tracking start")


def _subject(event_id: int, link: Link) -> str:
    return f"{event_id}:{link.outpoint}"


def _link_state(link: Link, linked_at: str) -> dict[str, Any]:
    return {
        "txid": link.txid,
        "vout": link.vout,
        "sats": link.sats,
        "source": link.source,
        "linked_at": linked_at,
    }


def _start_state(s: TrackingStart | None) -> dict[str, str] | None:
    return None if s is None else {"start": s.start.isoformat(), "entered_at": s.entered_at.isoformat()}


def _moment(value: object, what: str) -> str:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise TracingError(f"{what} is a timezone-aware moment")
    try:
        return value.astimezone(UTC).isoformat()
    except OverflowError:  # a moment at the very edge of the calendar
        raise TracingError(f"{what} is a moment within the calendar") from None


@contextmanager
def _refusals() -> Iterator[None]:
    """The schema's refusals as a `TracingError` with a fixed message: SQLite's text can carry values."""
    try:
        yield
    except sqlite3.IntegrityError:
        raise TracingError("the user DB refused the tracking record: a rule it breaks") from None


@contextmanager
def _damaged() -> Iterator[None]:
    """A stored row that can't be read, or that the module wouldn't write, is refused, never half-read."""
    try:
        yield
    except (ValueError, TypeError, ArithmeticError):
        raise TracingError(_DAMAGED) from None


__all__ = [
    "MAX_VOUT",
    "Link",
    "LinkSource",
    "Linked",
    "TracingError",
    "TrackingStart",
    "add_link",
    "all_links",
    "clear_tracking_start",
    "links",
    "remove_link",
    "set_tracking_start",
    "tracking_start",
    "tracking_starts",
]
