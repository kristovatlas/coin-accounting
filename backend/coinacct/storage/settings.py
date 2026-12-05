"""The user's settings in the user DB (PLAN §2; THREAT_MODEL T-207, T-503): read with their defaults,
and changed. A change isn't in the change log, whose kinds PLAN §2 lists; every report embeds the settings
it used instead (PLAN §8, T-503).

- **`time_zone`:** the IANA zone (such as `America/New_York`) an event's tax date is taken in (PLAN §7).
  Its default is `UTC` until the user sets one. A name must be `UTC` or an `Area/Location` zone in
  one of IANA's geographic areas (`America/New_York`, `Europe/Amsterdam`, `America/Argentina/Salta`),
  each part capitalised as IANA spells it, that this machine's database has. That leaves out
  `localtime` (the machine's own zone), the aliases outside those areas (`US/Eastern`, `EST5EDT`,
  `GMT`), the sign-inverted `Etc/GMT+5` and the `posix/` and `right/` variants. Some links inside the
  areas (`Asia/Calcutta`) are packaged separately on some systems, so a name another machine lacks
  is refused when read there, with the remedy. Loading the zone reads its one file of the system
  database, as using any zone does; the module lists no directory. A stored name is checked again
  when read: a damaged one, or one this machine's database lacks, is refused with the remedy (T-408).
- **`confirmations`:** how many blocks a transaction needs before the ledger treats what it names as
  final (T-207, T-506; m0015). Its default is 6 until the user sets one. It is a whole number from 1
  to 100: 0 would let a transaction only the mempool holds count, which T-207 forbids, and 100 blocks
  (about 17 hours) is already the depth Bitcoin itself asks of a coinbase before it can be spent; a
  higher one would only keep recent spends blocked longer. A stored value is checked again when read:
  a damaged one is refused with the remedy (T-408).
- **`price_proxy`:** how a price refresh reaches the price sources (PLAN §6, ADR 0039, T-302): `direct`,
  or a SOCKS5 proxy on this machine (Tor's is 127.0.0.1:9050), stored as
  `socks5://<address>:<port>` (an IPv6 address in brackets). It has no default: unset means the user
  hasn't chosen yet (ADR 0039: the first run asks), and no refresh runs until they have. The address
  must be a loopback IP address in its canonical form, the port a whole number from 1 to 65535; the
  proxy sees every host name, so it must be the user's own. A stored value is checked again when
  read: a damaged one is refused with the remedy (T-408).

`snapshot` and `refusals` give a caller outside `storage/` one read transaction, and SQLite's errors as
fixed messages: busy is `DbBusy`, anything else a `SettingsError`, never SQLite's text, which can name
the file (T-403).
"""

from __future__ import annotations

import ipaddress
import logging
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from coinacct.storage.db import DbBusy, DbError, transaction

log = logging.getLogger(__name__)

DEFAULT_TIME_ZONE: Final = "UTC"
DEFAULT_CONFIRMATIONS: Final = 6  # T-207's default
MIN_CONFIRMATIONS: Final = 1  # 0 would count a transaction only the mempool holds (T-207)
MAX_CONFIRMATIONS: Final = 100  # a coinbase's maturity; more only keeps recent spends blocked longer
# an IANA name: `UTC`, `Area/Location`, or `Area/Region/Location`, each part capitalised; never a path
_ZONE_NAME: Final = re.compile(r"[A-Z][A-Za-z0-9_+-]{0,30}(?:/[A-Z][A-Za-z0-9_+-]{0,30}){0,2}")


class SettingsError(DbError):
    """A setting the app refuses, with a fixed message that never echoes the value."""


_DAMAGED: Final = "the stored time zone can't be used here (T-408): set the time zone again"
_DAMAGED_CONFIRMATIONS: Final = "the stored confirmation threshold is damaged (T-408): set it again"
_BOUNDS: Final = (
    f"the confirmation threshold is a whole number from {MIN_CONFIRMATIONS} to {MAX_CONFIRMATIONS}"
)
_DIGITS: Final = re.compile(r"[1-9][0-9]{0,2}")  # as m0015 stores it: no sign, space or leading zero
DAMAGED_PROXY: Final = (
    "the stored choice of how to reach the price sources is damaged (T-408): choose it again"
)
PROXY_RULE: Final = (
    "the price proxy is direct, or a SOCKS5 proxy on this machine:"
    " a loopback address such as 127.0.0.1 and a port from 1 to 65535"
)
_HOST_CHARS: Final = re.compile(r"[0-9a-f:.]{2,45}")
# as stored: an IPv4 address, or an IPv6 one in brackets, then a port with no sign or leading zero
_PROXY_TEXT: Final = re.compile(r"socks5://(?:([0-9.]{7,15})|\[([0-9a-f:.]{2,45})\]):([1-9][0-9]{0,4})")


# IANA's geographic areas: a zone in one is a place, not an alias for an offset or a rule
_AREAS: Final = frozenset(
    {
        "Africa",
        "America",
        "Antarctica",
        "Arctic",
        "Asia",
        "Atlantic",
        "Australia",
        "Europe",
        "Indian",
        "Pacific",
    }
)


def _zone(name: str) -> ZoneInfo:
    if not isinstance(name, str) or not _ZONE_NAME.fullmatch(name):
        raise SettingsError("the time zone is UTC or a place, such as America/New_York")
    area, slash, _ = name.partition("/")
    if name != DEFAULT_TIME_ZONE and not (slash and area in _AREAS):
        raise SettingsError("the time zone is UTC or a place, such as America/New_York")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise SettingsError("this machine's time-zone database doesn't have that zone") from None


def time_zone_name(conn: sqlite3.Connection) -> str:
    """The stored time zone's name, checked as a write would check it."""
    row = conn.execute("SELECT value FROM setting WHERE key = 'time_zone'").fetchone()
    if row is None:
        return DEFAULT_TIME_ZONE
    try:
        _zone(row[0])
    except SettingsError:
        raise SettingsError(_DAMAGED) from None
    return str(row[0])


def time_zone(conn: sqlite3.Connection) -> ZoneInfo:
    """The zone tax dates are taken in."""
    return _zone(time_zone_name(conn))


def set_time_zone(conn: sqlite3.Connection, name: str) -> None:
    """Set the time zone."""
    _zone(name)
    with transaction(conn):
        conn.execute(
            "INSERT INTO setting (key, value) VALUES ('time_zone', ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (name,),
        )


def _confirmations(value: object) -> int:
    # a bool is an int to Python, but never a count of blocks
    if not isinstance(value, int) or isinstance(value, bool):
        raise SettingsError(_BOUNDS)
    if not MIN_CONFIRMATIONS <= value <= MAX_CONFIRMATIONS:
        raise SettingsError(_BOUNDS)
    return value


def confirmations(conn: sqlite3.Connection) -> int:
    """The confirmation threshold: how many blocks a transaction needs before what it names is final
    (T-207). A damaged stored value is refused with the remedy (T-408)."""
    row = conn.execute("SELECT value FROM setting WHERE key = 'confirmations'").fetchone()
    if row is None:
        return DEFAULT_CONFIRMATIONS
    if not isinstance(row[0], str) or not _DIGITS.fullmatch(row[0]):
        raise SettingsError(_DAMAGED_CONFIRMATIONS)
    try:
        return _confirmations(int(row[0]))
    except SettingsError:
        raise SettingsError(_DAMAGED_CONFIRMATIONS) from None


def set_confirmations(conn: sqlite3.Connection, value: int) -> None:
    """Set the confirmation threshold, from 1 to 100."""
    _confirmations(value)
    with transaction(conn):
        conn.execute(
            "INSERT INTO setting (key, value) VALUES ('confirmations', ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (str(value),),
        )


@dataclass(frozen=True, slots=True)
class PriceProxy:
    """How a price refresh reaches the sources: `direct`, or `socks5` with a loopback `host` and `port`."""

    mode: Literal["direct", "socks5"]
    host: str | None = None
    port: int | None = None


DIRECT: Final = PriceProxy("direct")


def _loopback(host: object) -> str:
    """The canonical text of a loopback IP address, or SettingsError."""
    # digits, hex, colons and dots only: no zone id (`%eth0`), which the stored form can't hold
    if not isinstance(host, str) or not _HOST_CHARS.fullmatch(host):
        raise SettingsError(PROXY_RULE)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise SettingsError(PROXY_RULE) from None
    if not address.is_loopback or str(address) != host:
        raise SettingsError(PROXY_RULE)
    return host


def _proxy_text(proxy: object) -> str:
    """The stored form of a valid choice, or SettingsError with the rule (never the value, T-403)."""
    if not isinstance(proxy, PriceProxy):
        raise SettingsError(PROXY_RULE)
    if proxy.mode == "direct" and proxy.host is None and proxy.port is None:
        return "direct"
    if proxy.mode != "socks5":
        raise SettingsError(PROXY_RULE)
    host = _loopback(proxy.host)
    port = proxy.port
    if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536:
        raise SettingsError(PROXY_RULE)
    return f"socks5://[{host}]:{port}" if ":" in host else f"socks5://{host}:{port}"


def _parse_proxy(text: object) -> PriceProxy:
    if text == "direct":
        return DIRECT
    if not isinstance(text, str) or not (m := _PROXY_TEXT.fullmatch(text)):
        raise SettingsError(DAMAGED_PROXY)
    v4, v6, port = m.groups()
    proxy = PriceProxy("socks5", v4 or v6, int(port))
    try:
        canonical = _proxy_text(proxy)
    except SettingsError:
        raise SettingsError(DAMAGED_PROXY) from None
    if canonical != text:  # as a write stores it, so an IPv4 address in brackets is refused too
        raise SettingsError(DAMAGED_PROXY)
    return proxy


def price_proxy(conn: sqlite3.Connection) -> PriceProxy | None:
    """The user's choice of how to reach the price sources; None until they have chosen (ADR 0039). A
    damaged stored value is refused with the remedy (T-408)."""
    row = conn.execute("SELECT value FROM setting WHERE key = 'price_proxy'").fetchone()
    if row is None:
        return None
    return _parse_proxy(row[0])


def set_price_proxy(conn: sqlite3.Connection, proxy: PriceProxy) -> None:
    """Set how a price refresh reaches the sources: `DIRECT`, or a SOCKS5 proxy on loopback."""
    text = _proxy_text(proxy)
    with transaction(conn):
        conn.execute(
            "INSERT INTO setting (key, value) VALUES ('price_proxy', ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (text,),
        )


@contextmanager
def refusals() -> Iterator[None]:
    """SQLite's errors as fixed messages, with only the error code in the log: busy is `DbBusy`, the
    schema's refusal or anything else a `SettingsError` (T-403)."""
    try:
        yield
    except sqlite3.Error as e:
        code = str(getattr(e, "sqlite_errorname", None) or type(e).__name__)
        log.warning("the settings couldn't use the user DB: %s", code)
        if code.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
            raise DbBusy("the user DB is busy; try again in a moment") from None
        raise SettingsError("the user DB can't be used right now; see the log") from None


@contextmanager
def snapshot(reader: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One read transaction on reader `reader`, so every read of the settings sees one snapshot
    (architecture §3), with SQLite's errors mapped (`refusals`). The caller closes it."""
    with refusals():
        reader.execute("BEGIN")
        yield reader
        reader.execute("COMMIT")


__all__ = [
    "DAMAGED_PROXY",
    "DEFAULT_CONFIRMATIONS",
    "DEFAULT_TIME_ZONE",
    "DIRECT",
    "MAX_CONFIRMATIONS",
    "MIN_CONFIRMATIONS",
    "PROXY_RULE",
    "PriceProxy",
    "SettingsError",
    "confirmations",
    "price_proxy",
    "refusals",
    "set_confirmations",
    "set_price_proxy",
    "set_time_zone",
    "snapshot",
    "time_zone",
    "time_zone_name",
]
