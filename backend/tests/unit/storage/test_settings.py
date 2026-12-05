"""The user's settings in the user DB (PLAN §2; THREAT_MODEL T-503). Synthetic data only."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import pytest

from coinacct.storage import accounts as ac
from coinacct.storage import events as ev
from coinacct.storage import settings
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import DbBusy, open_db
from coinacct.storage.migrations import STEPS

AT = "2026-10-14T12:00:00+00:00"


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    c = open_db(open_data_dir(str(d)))
    record_chain(c, "regtest")
    yield c
    c.close()


def test_the_time_zone_is_utc_until_set(conn: sqlite3.Connection) -> None:
    assert settings.time_zone_name(conn) == "UTC"
    assert settings.time_zone(conn) == ZoneInfo("UTC")


def test_setting_the_time_zone(conn: sqlite3.Connection) -> None:
    settings.set_time_zone(conn, "America/New_York")
    settings.set_time_zone(conn, "Europe/Berlin")
    assert settings.time_zone(conn) == ZoneInfo("Europe/Berlin")
    assert conn.execute("SELECT key, value FROM setting").fetchall() == [("time_zone", "Europe/Berlin")]


@pytest.mark.parametrize(
    "name",
    [
        "",
        "Not/A_Zone",
        "../../etc/passwd",
        "/usr/share/zoneinfo/UTC",
        "America/New York",
        "a" * 65,
        5,
        "localtime",  # the machine's own zone: not the same setting everywhere
        "posixrules",
        "Factory",
        "right/UTC",  # the leap-second variant
        "posix/America/New_York",
        "america/new_york",  # a case-insensitive filesystem would load it
        "US/Eastern",  # a backward-compatibility alias, missing from some systems
        "Etc/GMT+5",  # sign-inverted: UTC-5
        "EST5EDT",
        "GMT",
    ],
)
def test_a_name_that_isnt_a_zone_is_refused_without_echoing_it(
    conn: sqlite3.Connection, name: object
) -> None:
    with pytest.raises(settings.SettingsError) as refused:
        settings.set_time_zone(conn, name)  # type: ignore[arg-type]
    if isinstance(name, str) and name:
        assert name not in str(refused.value)
    assert settings.time_zone_name(conn) == "UTC"


def test_the_schema_refuses_an_unknown_setting(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO setting (key, value) VALUES ('proxy', 'x')")


@pytest.mark.parametrize("stored", ["Not/A_Zone", "localtime", "x;y"])
def test_a_damaged_stored_zone_is_refused_when_read_t408(conn: sqlite3.Connection, stored: str) -> None:
    conn.execute("INSERT INTO setting (key, value) VALUES ('time_zone', ?)", (stored,))
    for read in (settings.time_zone_name, settings.time_zone):
        with pytest.raises(settings.SettingsError, match="set the time zone again") as refused:
            read(conn)
        assert stored not in str(refused.value)


@pytest.mark.parametrize("value", ["", "x" * 65])
def test_the_schema_bounds_a_settings_value(conn: sqlite3.Connection, value: str) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO setting (key, value) VALUES ('time_zone', ?)", (value,))


def test_the_upgrade_from_schema_11_keeps_every_row_adr0038(tmp_path: Path) -> None:
    d = tmp_path / "old"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    old = open_db(data, steps=list(STEPS[:11]))
    try:
        record_chain(old, "regtest")
        wallet = ac.add_tax_account(old, "Wallet", "self_custody")
        bought = ev.add_event(
            old, ev.Event("buy", wallet, datetime(2025, 1, 2, tzinfo=UTC), 10, Decimal("1.00")), at=AT
        )
        before = [
            old.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()  # noqa: S608 - constant names
            for table in ("tax_account", "event", "change_log")
        ]
    finally:
        old.close()
    conn = open_db(data)
    try:
        after = [
            conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()  # noqa: S608 - constant names
            for table in ("tax_account", "event", "change_log")
        ]
        assert after == before
        assert conn.execute("PRAGMA user_version").fetchone() == (len(STEPS),)
        assert settings.time_zone_name(conn) == "UTC"
        settings.set_time_zone(conn, "Europe/Berlin")
        assert ev.events(conn)[0].id == bought
    finally:
        conn.close()


@pytest.mark.parametrize(
    "name", ["America/Argentina/Buenos_Aires", "America/Port-au-Prince", "Asia/Kolkata", "Pacific/Kiritimati"]
)
def test_canonical_zones_of_every_shape_are_accepted(conn: sqlite3.Connection, name: str) -> None:
    settings.set_time_zone(conn, name)
    assert settings.time_zone(conn) == ZoneInfo(name)


def test_every_place_this_machine_has_fits_the_pattern_and_the_schema() -> None:
    places = [n for n in available_timezones() if n.split("/", 1)[0] in settings._AREAS]
    assert all(settings._ZONE_NAME.fullmatch(n) and len(n) <= 64 for n in places)


@pytest.mark.parametrize("name", ["Europe/Amsterdam", "Europe/Oslo", "America/St_Thomas"])
def test_zones_merged_into_links_upstream_are_still_accepted(conn: sqlite3.Connection, name: str) -> None:
    settings.set_time_zone(conn, name)  # tzdata 2022b made these links; they are still the users' places
    assert settings.time_zone(conn) == ZoneInfo(name)


@pytest.mark.parametrize("error", [ZoneInfoNotFoundError, ValueError, OSError])
def test_a_zone_that_wont_load_is_refused_with_a_fixed_message(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    def broken(name: str) -> ZoneInfo:
        raise error("a damaged or missing file")

    monkeypatch.setattr(settings, "ZoneInfo", broken)
    with pytest.raises(settings.SettingsError, match="doesn't have that zone"):
        settings.set_time_zone(conn, "America/New_York")
    conn.execute("INSERT INTO setting (key, value) VALUES ('time_zone', 'America/New_York')")
    with pytest.raises(settings.SettingsError, match="set the time zone again"):
        settings.time_zone(conn)


def test_an_alias_is_refused_with_the_rule() -> None:
    with pytest.raises(settings.SettingsError, match="UTC or a place"):
        settings._zone("US/Eastern")


def test_the_confirmation_threshold_is_6_until_set_t207(conn: sqlite3.Connection) -> None:
    assert settings.confirmations(conn) == settings.DEFAULT_CONFIRMATIONS == 6
    assert conn.execute("SELECT count(*) FROM setting").fetchone() == (0,)


@pytest.mark.parametrize("value", [1, 3, 10, 100])
def test_setting_the_confirmation_threshold_t207(conn: sqlite3.Connection, value: int) -> None:
    settings.set_confirmations(conn, 6)
    settings.set_confirmations(conn, value)
    assert settings.confirmations(conn) == value
    assert conn.execute("SELECT key, value FROM setting").fetchall() == [("confirmations", str(value))]


def test_the_confirmation_threshold_and_the_time_zone_are_kept_apart(conn: sqlite3.Connection) -> None:
    settings.set_time_zone(conn, "Europe/Berlin")
    settings.set_confirmations(conn, 12)
    assert (settings.time_zone_name(conn), settings.confirmations(conn)) == ("Europe/Berlin", 12)


@pytest.mark.parametrize("value", [0, -1, 101, 10**30, True, False, "6", 6.0, None])
def test_a_threshold_out_of_range_or_not_a_whole_number_is_refused_t207(
    conn: sqlite3.Connection, value: object
) -> None:
    """0 would count a transaction only the mempool holds (T-207); the message states the rule, never
    the value (T-403)."""
    settings.set_confirmations(conn, 4)
    with pytest.raises(settings.SettingsError, match="a whole number from 1 to 100") as refused:
        settings.set_confirmations(conn, value)  # type: ignore[arg-type]
    assert repr(value) not in str(refused.value).replace("1 to 100", "")
    assert settings.confirmations(conn) == 4


def test_the_confirmation_threshold_persists_across_a_reopen_t207(tmp_path: Path) -> None:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    first = open_db(data)
    try:
        record_chain(first, "regtest")
        settings.set_confirmations(first, 9)
    finally:
        first.close()
    again = open_db(data)
    try:
        assert settings.confirmations(again) == 9
    finally:
        again.close()


@pytest.mark.parametrize("value", ["0", "101", "06", "-1", " 6", "6.0", "x", "1000"])
def test_the_schema_refuses_a_threshold_out_of_range(conn: sqlite3.Connection, value: str) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO setting (key, value) VALUES ('confirmations', ?)", (value,))


@pytest.mark.parametrize("stored", ["0", "101", "06", "999", "x", "6 "])
def test_a_damaged_stored_threshold_is_refused_when_read_t408(conn: sqlite3.Connection, stored: str) -> None:
    conn.execute("PRAGMA ignore_check_constraints = ON")  # as an edit outside the app would
    conn.execute("INSERT INTO setting (key, value) VALUES ('confirmations', ?)", (stored,))
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(settings.SettingsError, match="confirmation threshold is damaged") as refused:
        settings.confirmations(conn)
    assert stored not in str(refused.value).replace("T-408", "")


def test_the_upgrade_from_schema_14_keeps_the_time_zone_m0015(tmp_path: Path) -> None:
    d = tmp_path / "old"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    old = open_db(data, steps=list(STEPS[:14]))
    try:
        record_chain(old, "regtest")
        settings.set_time_zone(old, "Europe/Berlin")
        with pytest.raises(sqlite3.IntegrityError):  # schema 14 has no such setting
            old.execute("INSERT INTO setting (key, value) VALUES ('confirmations', '6')")
    finally:
        old.close()
    conn = open_db(data)
    try:
        assert conn.execute("PRAGMA user_version").fetchone() == (len(STEPS),)
        assert settings.time_zone_name(conn) == "Europe/Berlin"
        assert settings.confirmations(conn) == 6
        settings.set_confirmations(conn, 2)
        assert conn.execute("SELECT key, value FROM setting ORDER BY key").fetchall() == [
            ("confirmations", "2"),
            ("time_zone", "Europe/Berlin"),
        ]
    finally:
        conn.close()


def test_sqlites_errors_are_fixed_messages(conn: sqlite3.Connection) -> None:
    def fail(code: str) -> None:
        with settings.refusals():
            e = sqlite3.OperationalError("disk I/O error in /secret/user.db")
            e.sqlite_errorname = code
            raise e

    with pytest.raises(DbBusy):
        fail("SQLITE_BUSY")
    with pytest.raises(settings.SettingsError, match="can't be used right now") as refused:
        fail("SQLITE_IOERR")
    assert "secret" not in str(refused.value)


def test_the_price_proxy_is_unchosen_until_set_adr0039(conn: sqlite3.Connection) -> None:
    assert settings.price_proxy(conn) is None
    assert conn.execute("SELECT count(*) FROM setting").fetchone() == (0,)


@pytest.mark.parametrize(
    ("proxy", "stored"),
    [
        (settings.DIRECT, "direct"),
        (settings.PriceProxy("socks5", "127.0.0.1", 9050), "socks5://127.0.0.1:9050"),
        (settings.PriceProxy("socks5", "127.1.2.3", 1), "socks5://127.1.2.3:1"),
        (settings.PriceProxy("socks5", "::1", 65535), "socks5://[::1]:65535"),
    ],
)
def test_setting_the_price_proxy_t302(
    conn: sqlite3.Connection, proxy: settings.PriceProxy, stored: str
) -> None:
    settings.set_price_proxy(conn, settings.PriceProxy("socks5", "127.0.0.1", 9150))
    settings.set_price_proxy(conn, proxy)
    assert settings.price_proxy(conn) == proxy
    assert conn.execute("SELECT key, value FROM setting").fetchall() == [("price_proxy", stored)]


@pytest.mark.parametrize(
    "proxy",
    [
        settings.PriceProxy("socks5", "10.0.0.5", 9050),  # another machine on the network
        settings.PriceProxy("socks5", "192.0.2.7", 9050),
        settings.PriceProxy("socks5", "localhost", 9050),  # a name, resolved who knows where
        settings.PriceProxy("socks5", "::ffff:10.0.0.5", 9050),
        settings.PriceProxy("socks5", "fe80::1%eth0", 9050),
        settings.PriceProxy("socks5", "127.000.000.001", 9050),
        settings.PriceProxy("socks5", "0:0:0:0:0:0:0:1", 9050),  # loopback, but not as stored
        settings.PriceProxy("socks5", "127.0.0.1", 0),
        settings.PriceProxy("socks5", "127.0.0.1", 65536),
        settings.PriceProxy("socks5", "127.0.0.1", True),
        settings.PriceProxy("socks5", "127.0.0.1", None),
        settings.PriceProxy("socks5", None, 9050),
        settings.PriceProxy("direct", "127.0.0.1", 9050),
        settings.PriceProxy("http", "127.0.0.1", 9050),  # type: ignore[arg-type]
        "direct",
    ],
)
def test_a_proxy_off_this_machine_or_malformed_is_refused_without_echoing_it_t302_t403(
    conn: sqlite3.Connection, proxy: object
) -> None:
    settings.set_price_proxy(conn, settings.DIRECT)
    with pytest.raises(settings.SettingsError) as refused:
        settings.set_price_proxy(conn, proxy)  # type: ignore[arg-type]
    assert str(refused.value) == settings.PROXY_RULE
    host = getattr(proxy, "host", None)
    if host is not None and host != "127.0.0.1":
        assert host not in str(refused.value)
    assert settings.price_proxy(conn) == settings.DIRECT


@pytest.mark.parametrize(
    "value",
    ["", "Direct", "socks5://", "http://127.0.0.1:9050", "socks5://127.0.0.1:0", "socks5://127.0.0.1"],
)
def test_the_schema_refuses_a_price_proxy_of_another_shape(conn: sqlite3.Connection, value: str) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO setting (key, value) VALUES ('price_proxy', ?)", (value,))


@pytest.mark.parametrize(
    "stored",
    [
        "socks5://10.0.0.5:9050",  # the shape the schema allows, but off this machine
        "socks5://127.0.0.1:65536",
        "socks5://127.0.0.1:09050",
        "socks5://[127.0.0.1]:9050",
        "socks5://::1:9050",
        "socks5://[0:0:0:0:0:0:0:1]:9050",
        "socks5://localhost:9050",
        "socks5://127.0.0.1:9050 ",
    ],
)
def test_a_damaged_stored_price_proxy_is_refused_when_read_t408(
    conn: sqlite3.Connection, stored: str
) -> None:
    conn.execute("PRAGMA ignore_check_constraints = ON")  # as an edit outside the app would
    conn.execute("INSERT INTO setting (key, value) VALUES ('price_proxy', ?)", (stored,))
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(settings.SettingsError, match="choose it again") as refused:
        settings.price_proxy(conn)
    assert stored.strip() not in str(refused.value)
    settings.set_price_proxy(conn, settings.DIRECT)  # the remedy
    assert settings.price_proxy(conn) == settings.DIRECT


def test_the_price_proxy_is_kept_apart_from_the_other_settings(conn: sqlite3.Connection) -> None:
    settings.set_time_zone(conn, "Europe/Berlin")
    settings.set_confirmations(conn, 12)
    settings.set_price_proxy(conn, settings.PriceProxy("socks5", "127.0.0.1", 9050))
    assert (settings.time_zone_name(conn), settings.confirmations(conn)) == ("Europe/Berlin", 12)
    assert settings.price_proxy(conn) == settings.PriceProxy("socks5", "127.0.0.1", 9050)


def test_the_upgrade_from_schema_21_keeps_every_setting_m0022(tmp_path: Path) -> None:
    d = tmp_path / "old"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    old = open_db(data, steps=list(STEPS[:21]))
    try:
        record_chain(old, "regtest")
        settings.set_time_zone(old, "Europe/Berlin")
        settings.set_confirmations(old, 3)
        with pytest.raises(sqlite3.IntegrityError):  # schema 21 has no such setting
            old.execute("INSERT INTO setting (key, value) VALUES ('price_proxy', 'direct')")
    finally:
        old.close()
    conn = open_db(data)
    try:
        assert conn.execute("PRAGMA user_version").fetchone() == (len(STEPS),) == (22,)
        assert (settings.time_zone_name(conn), settings.confirmations(conn)) == ("Europe/Berlin", 3)
        assert settings.price_proxy(conn) is None
        settings.set_price_proxy(conn, settings.DIRECT)
        assert conn.execute("SELECT key, value FROM setting ORDER BY key").fetchall() == [
            ("confirmations", "3"),
            ("price_proxy", "direct"),
            ("time_zone", "Europe/Berlin"),
        ]
        for value in ("0", "101", "06"):  # m0015's rule for the threshold is still there
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("UPDATE setting SET value = ? WHERE key = 'confirmations'", (value,))
    finally:
        conn.close()
