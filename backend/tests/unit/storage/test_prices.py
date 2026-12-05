"""Daily prices in the user DB (PLAN §2, §6; ADR 0039; T-303, T-304, T-408). Synthetic prices only."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from coinacct.storage import accounts as ac
from coinacct.storage import events as ev
from coinacct.storage import prices as pr
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import DbBusy, open_db, open_reader
from coinacct.storage.db import transaction as db_transaction
from coinacct.storage.migrations import STEPS

AT = datetime(2026, 10, 14, 12, tzinfo=UTC)
D = Decimal
HASH = "ab" * 32


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    c = open_db(open_data_dir(str(d)))
    record_chain(c, "regtest")
    yield c
    c.close()


def p(
    day: str, price: str, currency: Any = "USD", method: Any = "reference", source: str = "coinmetrics"
) -> pr.Price:
    return pr.Price(date.fromisoformat(day), currency, D(price), method, source)


def bypass(conn: sqlite3.Connection) -> None:
    """Damage that bypasses the module and the schema: its CHECKs off, and its guarding triggers gone."""
    conn.execute("PRAGMA ignore_check_constraints = ON")
    for trigger in (
        "price_changes_with_its_batch",
        "price_batch_is_append_only_update",
        "price_batch_is_append_only_delete",
        "price_fetched_is_never_removed",
    ):
        conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")


def gap(first: str, last: str) -> dict[str, str]:
    return {"first": first, "last": last}


def review(**kw: Any) -> dict[str, Any]:
    """A refresh's review flags with every kind present, as the price cache records them."""
    empty: dict[str, list[Any]] = {"USD": [], "EUR": [], "GBP": []}
    return {
        "mismatches": [],
        "reference_gaps": [],
        "reference_outliers": [],
        "gaps": empty,
        "outliers": empty,
    } | kw


def refresh(conn: sqlite3.Connection, *rows: pr.Price, **kw: Any) -> int:
    reference = [r.day for r in rows if r.currency == "USD" and r.method == "reference"]
    args: dict[str, Any] = {
        "hashes": {"coinmetrics": HASH, "ecb": HASH, "bitstamp": HASH},
        "usd_stale": not reference,
    }
    args |= {"usd_through": max(reference) if reference else None, "flags": review(), "at": AT} | kw
    batch = pr.store_refresh(conn, rows, **args)
    assert batch is not None
    return batch


def test_a_refresh_is_stored_with_its_batch_and_read_back(conn: sqlite3.Connection) -> None:
    batch = refresh(
        conn,
        p("2025-01-01", "93000.12"),
        p("2025-01-02", "94000.00"),
        p("2025-01-01", "90000.10", "EUR", "fx", "ecb"),
    )
    assert pr.prices(conn, "USD") == [p("2025-01-01", "93000.12"), p("2025-01-02", "94000.00")]
    assert pr.price_on(conn, date(2025, 1, 1), "EUR") == p("2025-01-01", "90000.10", "EUR", "fx", "ecb")
    assert pr.price_on(conn, date(2025, 1, 3), "USD") is None
    last = pr.last_refresh(conn)
    assert last == pr.Batch(
        batch,
        AT,
        "refresh",
        date(2025, 1, 2),
        False,
        {"coinmetrics": HASH, "ecb": HASH, "bitstamp": HASH},
        review(revised=[], kept_import=[], upgraded=[], display_updated=[]),
    )


def test_a_later_refresh_keeps_stored_days_and_records_revisions_t304(conn: sqlite3.Connection) -> None:
    first = refresh(conn, p("2025-01-01", "93000.12"), p("2025-01-02", "94000.00"))
    imp = [p("2025-01-02", "1.00", method="import", source="csv-import")]
    pr.store_import(conn, imp, file_hash=HASH, at=AT)
    second = refresh(
        conn,
        p("2025-01-01", "93000.99"),
        p("2025-01-02", "94000.50"),
        p("2025-01-03", "95000.00"),
        usd_stale=True,
    )
    assert pr.prices(conn, "USD") == [
        p("2025-01-01", "93000.12"),  # the cache is authoritative once fetched
        p("2025-01-02", "1.00", method="import", source="csv-import"),  # the user's own price stands
        p("2025-01-03", "95000.00"),  # a new day is added
    ]
    last = pr.last_refresh(conn)
    assert last is not None and (last.id, last.usd_stale) == (second, True)
    assert last.flags["revised"] == [  # the source's new value for a stored day, kept for review
        {"day": "2025-01-01", "currency": "USD", "price": "93000.12", "method": "reference"}
        | {"source": "coinmetrics", "batch": first, "fetched": "93000.99", "fetched_method": "reference"}
        | {"fetched_source": "coinmetrics"}
    ]


def test_a_refresh_that_agrees_records_no_revision(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    refresh(conn, p("2025-01-01", "93000.12"), p("2025-01-02", "94000.00"))
    last = pr.last_refresh(conn)
    assert last is not None and all(last.flags[k] == [] for k in ("revised", "kept_import", "upgraded"))


def test_an_import_replaces_whatever_the_day_had(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(
        conn, [p("2025-01-01", "92000.00", method="import", source="csv-import")], file_hash=HASH, at=AT
    )
    assert pr.prices(conn, "USD") == [p("2025-01-01", "92000.00", method="import", source="csv-import")]
    assert pr.last_refresh(conn) is not None and pr.last_refresh(conn).kind == "refresh"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "bad",
    [
        p("2025-01-02", "0.00"),
        p("2025-01-02", "-1.00"),
        p("2025-01-02", "1.001"),
        p("2025-01-02", "1E+3"),
        p("2025-01-02", "1000000000000000.00"),  # 16 integer digits
        p("2008-12-31", "1.00"),  # before Bitcoin's first block
        p("2025-01-02", "1.00", currency="JPY"),
        p("2025-01-02", "1.00", method="guess"),
        p("2025-01-02", "1.00", source=""),
        p("2025-01-02", "1.00", method="import"),  # a refresh never stores an imported price
        p("2025-01-02", "1.00", method="fx", source="ecb"),  # a USD price is never a conversion (ADR 0039)
        p("2025-01-01", "2.00"),  # the same day twice in one batch
    ],
)
def test_a_refresh_with_any_bad_price_stores_nothing_t304(conn: sqlite3.Connection, bad: pr.Price) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    with pytest.raises(pr.PriceStoreError):
        refresh(conn, p("2025-01-01", "1.00"), bad)
    assert pr.prices(conn, "USD") == [p("2025-01-01", "93000.12")]  # the cache stays as it was
    assert conn.execute("SELECT count(*) FROM price_batch").fetchone() == (1,)


@pytest.mark.parametrize(
    "kw",
    [
        {"hashes": {"coinmetrics": "not-a-hash"}},
        {"usd_stale": 1},
        {"usd_through": "2025-01-02"},
        {"flags": review(mismatches=[{"x": float("nan")}])},
        {"at": datetime(2026, 10, 14, 12)},  # no zone
        {
            "flags": review(mismatches=[{"error": ValueError("boom")}])
        },  # not plain data: never stored as its text
        {"flags": {"mismatches": []}},  # a kind missing
        {"flags": review(extra=[])},  # a kind no refresh writes
        {"flags": review(gaps={"USD": []})},  # a currency missing
        {"flags": review(mismatches=[5])},  # an entry that isn't a record
        {"flags": review(mismatches=[{}])},  # a record without its fields
        {
            "flags": review(
                mismatches=[{"day": "2025-01-01", "reference": "1.00", "typical": "1.00", "x": "1"}]
            )
        },
        {"flags": review(reference_gaps=[{"first": "2025-01-02", "last": "2025-01-01"}])},  # out of order
        {"flags": review(reference_outliers=[{"day": "2025-01-01", "previous": "1", "price": "2.00"}])},
        {
            "flags": review(
                reference_gaps=[
                    {"first": "2025-01-01", "last": "2025-01-05"},
                    {"first": "2025-01-04", "last": "2025-01-06"},
                ]
            )
        },  # overlapping gaps
        {"flags": review(mismatches=[{"day": "2025-02-29", "reference": "1.00", "typical": "1.00"}])},
        {"usd_through": date(2008, 1, 1)},
        {"usd_through": datetime(2025, 1, 2, tzinfo=UTC)},  # a moment, not a day
        {"hashes": {}},  # a refresh records its sources' hashes
        {"usd_through": None},  # a reference rate with no priced day, not marked stale
    ],
)
def test_a_refresh_with_a_bad_record_stores_nothing(conn: sqlite3.Connection, kw: dict[str, Any]) -> None:
    with pytest.raises(pr.PriceStoreError):
        refresh(conn, p("2025-01-01", "93000.12"), **kw)
    assert conn.execute("SELECT count(*) FROM price").fetchone() == (0,)


def test_an_import_stores_only_the_users_own_prices(conn: sqlite3.Connection) -> None:
    with pytest.raises(pr.PriceStoreError, match=r"^an import stores the user's own prices$"):
        pr.store_import(conn, [p("2025-01-01", "1.00")], file_hash=HASH, at=AT)
    with pytest.raises(pr.PriceStoreError, match=r"^an import stores the user's own prices$"):
        pr.store_import(conn, [], file_hash=HASH, at=AT)


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO price VALUES ('2025-01-01', 'USD', '1.5', 'reference', 's', 1)",
        "INSERT INTO price VALUES ('2025-01-01', 'USD', '01.50', 'reference', 's', 1)",
        "INSERT INTO price VALUES ('2025-01-01', 'USD', '1.2.34', 'reference', 's', 1)",
        "INSERT INTO price VALUES ('2025-01-01', 'USD', '0.00', 'reference', 's', 1)",
        "INSERT INTO price VALUES ('2025-01-01', 'JPY', '1.50', 'reference', 's', 1)",
        "INSERT INTO price VALUES ('2025-01-01', 'USD', '1.50', 'guess', 's', 1)",
        "INSERT INTO price VALUES ('2025-01-01', 'USD', '1.50', 'reference', 's', 99)",  # no such batch
        "INSERT INTO price VALUES ('2025-01-01', 'USD', '1.50', 'fx', 's', 1)",  # USD is never converted
        # an import's price in a refresh's batch
        "INSERT INTO price VALUES ('2025-01-01', 'USD', '1.50', 'import', 's', 1)",
        "UPDATE price SET method = 'import'",  # a fetched price passed off as the user's
        # a reference rate with no priced day, not marked stale
        "INSERT INTO price_batch (at, kind, usd_stale, hashes, flags)"
        " VALUES ('2026-10-14T12:00:00+00:00', 'refresh', 0, '{\"s\": \"x\"}', '{}')",
        "INSERT INTO price_batch (at, kind, usd_stale, hashes, flags)"
        " VALUES ('2026-10-14T12:00:00+00:00', 'import', 0, '{}', '{}')",  # an import records its file
        "INSERT INTO price_batch (at, kind, usd_stale, hashes, flags)"
        " VALUES ('2026-10-14T12:00:00+00:00', 'import', 1, '{}', '{}')",  # only a refresh is stale
    ],
)
def test_the_schema_refuses_what_the_module_would(conn: sqlite3.Connection, sql: str) -> None:
    refresh(conn, p("2025-01-02", "1.00"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql)


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE price SET source = ''",
        "UPDATE price SET day = '2025-13-45'",
        "UPDATE price SET day = '2008-01-01'",
        "UPDATE price_batch SET at = 'not a moment at all!'",
        'UPDATE price_batch SET hashes = \'{"coinmetrics": "x"}\'',
        "UPDATE price_batch SET at = '2026-10-14T17:00:00+05:00'",  # not as the module writes it
        "UPDATE price_batch SET usd_through = '2008-01-01'",
        "UPDATE price_batch SET usd_through = '20250102'",  # another ISO form, never the module's
        "UPDATE price_batch SET hashes = '{}'",  # a refresh without its hashes
        "UPDATE price SET day = '20250101'",
        "UPDATE price SET method = 'fx'",  # a USD price converted
        "UPDATE price SET day = '2026-10-14'",  # the batch's own day: not a complete one
        "UPDATE price_batch SET usd_through = '2026-10-14'",
    ],
)
def test_a_damaged_row_is_refused_when_read_t408(conn: sqlite3.Connection, damage: str) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    bypass(conn)  # damage that bypasses the module and the schema
    conn.execute(damage)
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    if damage.startswith("UPDATE price_batch"):
        with pytest.raises(pr.PriceStoreError, match="damaged"):
            pr.last_refresh(conn)
        return
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.prices(conn, "USD")
    if "day =" not in damage:  # a moved day is no longer found by its old one
        with pytest.raises(pr.PriceStoreError, match="damaged"):
            pr.price_on(conn, date(2025, 1, 1), "USD")


def test_an_import_records_its_files_hash_t303(conn: sqlite3.Connection) -> None:
    pr.store_import(
        conn, [p("2025-01-01", "1.00", method="import", source="csv-import")], file_hash=HASH, at=AT
    )
    assert conn.execute("SELECT kind, hashes FROM price_batch").fetchall() == [
        ("import", f'{{"upload": "{HASH}"}}')
    ]
    with pytest.raises(pr.PriceStoreError, match=r"^an import records its file's SHA-256$"):
        pr.store_import(
            conn, [p("2025-01-02", "1.00", method="import", source="csv-import")], file_hash="x", at=AT
        )


def test_an_empty_refresh_is_refused_t304(conn: sqlite3.Connection) -> None:
    with pytest.raises(pr.PriceStoreError, match=r"^a refresh stores the prices it fetched$"):
        refresh(conn)
    assert conn.execute("SELECT count(*) FROM price_batch").fetchone() == (0,)


def test_clearing_an_import_lets_the_next_refresh_fill_the_day_again(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"), p("2025-01-02", "94000.00"))
    pr.store_import(
        conn, [p("2025-01-02", "1.00", method="import", source="csv-import")], file_hash=HASH, at=AT
    )
    pr.clear_import(conn, [date(2025, 1, 1), date(2025, 1, 2)], "USD", at=AT)
    assert pr.prices(conn, "USD") == [p("2025-01-01", "93000.12")]  # a fetched day is left as it was
    refresh(conn, p("2025-01-01", "93000.12"), p("2025-01-02", "94000.50"))
    assert pr.price_on(conn, date(2025, 1, 2), "USD") == p("2025-01-02", "94000.50")
    kinds = [k for (k,) in conn.execute("SELECT kind FROM price_batch ORDER BY id")]
    assert kinds == ["refresh", "import", "clear", "refresh"]
    with pytest.raises(pr.PriceStoreError, match=r"^clearing names the days$"):
        pr.clear_import(conn, [], "USD", at=AT)


def test_the_fetch_start_never_depends_on_imported_prices_t301(conn: sqlite3.Connection) -> None:
    assert pr.fetched_through(conn) is None
    refresh(conn, p("2025-01-01", "93000.12"), usd_through=date(2025, 1, 1))
    for day in ("2025-01-01", "2025-06-01"):  # over the last fetched day, and after it
        imp = [p(day, "1.00", method="import", source="csv-import")]
        pr.store_import(conn, imp, file_hash=HASH, at=AT)
        assert pr.fetched_through(conn) == date(2025, 1, 1)


def test_a_batchs_time_is_stored_in_utc(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"), at=datetime.fromisoformat("2026-10-14T17:00:00+05:00"))
    last = pr.last_refresh(conn)
    assert last is not None and last.at.isoformat() == "2026-10-14T12:00:00+00:00"


def test_the_upgrade_from_schema_12_keeps_every_row_adr0038(tmp_path: Path) -> None:
    d = tmp_path / "old"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    old = open_db(data, steps=list(STEPS[:12]))
    tables = ("tax_account", "event", "identification", "change_log", "setting")
    try:
        record_chain(old, "regtest")
        wallet = ac.add_tax_account(old, "Wallet", "self_custody")
        sale = ev.add_event(
            old, ev.Event("sell", wallet, datetime(2025, 1, 2, tzinfo=UTC), 10, D("1.00")), at=AT.isoformat()
        )
        ev.identify(old, sale, (ev.Choice("e1", 10),), datetime(2025, 1, 2, tzinfo=UTC), at=AT.isoformat())
        old.execute("INSERT INTO setting VALUES ('time_zone', 'Europe/Berlin')")
        before = [old.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in tables]  # noqa: S608 - constant names
    finally:
        old.close()
    conn = open_db(data)
    try:
        assert [conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in tables] == before  # noqa: S608
        assert conn.execute("PRAGMA user_version").fetchone() == (len(STEPS),)  # the latest step
        refresh(conn, p("2025-01-01", "93000.12"))
        pr.store_import(
            conn, [p("2025-01-02", "1.00", method="import", source="csv-import")], file_hash=HASH, at=AT
        )
        assert len(pr.prices(conn, "USD")) == 2
    finally:
        conn.close()


def test_a_price_read_back_must_match_the_kind_of_batch_that_wrote_it_t408(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(
        conn, [p("2025-01-02", "1.00", method="import", source="csv-import")], file_hash=HASH, at=AT
    )
    conn.execute(
        "DROP TRIGGER price_keeps_its_kind_of_batch"
    )  # damage that bypasses the module and the schema
    conn.execute("UPDATE price SET batch_id = 2 WHERE day = '2025-01-01'")  # a fetched price in an import
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.prices(conn, "USD")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.price_on(conn, date(2025, 1, 1), "USD")


def test_a_refresh_with_no_reference_day_is_recorded_stale(conn: sqlite3.Connection) -> None:
    refresh(
        conn,
        p("2025-01-01", "93000.12", method="typical", source="bitstamp"),
        usd_through=None,
        usd_stale=True,
    )
    last = pr.last_refresh(conn)
    assert last is not None and (last.usd_through, last.usd_stale) == (None, True)


def test_an_import_and_a_clear_record_what_they_replaced_and_removed(conn: sqlite3.Connection) -> None:
    fetched = refresh(conn, p("2025-01-01", "93000.12"))
    first = pr.store_import(
        conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT
    )
    second = pr.store_import(
        conn, [p("2025-01-01", "2.00", method="import", source="csv")], file_hash=HASH, at=AT
    )
    cleared = pr.clear_import(conn, [date(2025, 1, 1)], "USD", at=AT)
    row = {"day": "2025-01-01", "currency": "USD"}
    first_b, second_b, cleared_b = (pr.batch(conn, b) for b in (first, second, cleared))
    assert first_b is not None and first_b.flags == {
        "replaced": [
            row | {"price": "93000.12", "method": "reference", "source": "coinmetrics", "batch": fetched}
        ]
    }
    assert second_b is not None and second_b.flags == {
        "replaced": [row | {"price": "1.00", "method": "import", "source": "csv", "batch": first}]
    }
    assert cleared_b is not None and cleared_b.flags == {
        "currency": "USD",
        "removed": [row | {"price": "2.00", "method": "import", "source": "csv", "batch": second}],
    }


def test_each_price_names_the_batch_that_wrote_it_t303(conn: sqlite3.Connection) -> None:
    fetched = refresh(conn, p("2025-01-01", "93000.12"))
    imported = pr.store_import(
        conn, [p("2025-01-02", "1.00", method="import", source="csv")], file_hash=HASH, at=AT
    )
    assert [x.batch for x in pr.prices(conn, "USD")] == [fetched, imported]
    stored = pr.price_on(conn, date(2025, 1, 2), "USD")
    assert stored is not None and stored.batch == imported
    b = pr.batch(conn, imported)
    assert b is not None and b.hashes == {"upload": HASH}
    assert pr.batch(conn, 999) is None


def test_clearing_one_currency_leaves_the_others(conn: sqlite3.Connection) -> None:
    usd = p("2025-01-01", "1.00", method="import", source="csv")
    eur = p("2025-01-01", "2.00", "EUR", "import", "csv")
    pr.store_import(conn, [usd, eur], file_hash=HASH, at=AT)
    pr.clear_import(conn, [date(2025, 1, 1)], "EUR", at=AT)
    assert pr.prices(conn, "USD") == [usd]
    assert pr.prices(conn, "EUR") == []


@pytest.mark.parametrize(
    "days", [[datetime(2025, 1, 1, tzinfo=UTC)], [date(2025, 1, 1), "2025-01-02"], "2025-01-01"]
)
def test_clearing_refuses_anything_but_days(conn: sqlite3.Connection, days: Any) -> None:
    with pytest.raises(pr.PriceStoreError, match=r"^clearing names the days$"):
        pr.clear_import(conn, days, "USD", at=AT)
    with pytest.raises(pr.PriceStoreError, match=r"^a price's currency is USD, EUR or GBP$"):
        pr.clear_import(conn, [date(2025, 1, 1)], "JPY", at=AT)


def test_a_price_is_asked_for_by_a_day_not_a_moment(conn: sqlite3.Connection) -> None:
    with pytest.raises(pr.PriceStoreError, match=r"^a price is asked for by day and a supported currency$"):
        pr.price_on(conn, datetime(2025, 1, 1, tzinfo=UTC), "USD")


def test_no_price_comes_from_a_clear_batch(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(conn, [p("2025-01-05", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    cleared = pr.clear_import(conn, [date(2025, 1, 5)], "USD", at=AT)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO price VALUES ('2025-01-02', 'USD', '1.50', 'reference', 's', ?)", (cleared,)
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE price SET batch_id = ?", (cleared,))
    conn.execute(
        "DROP TRIGGER price_keeps_its_kind_of_batch"
    )  # damage that bypasses the module and the schema
    conn.execute("UPDATE price SET batch_id = ?", (cleared,))
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.prices(conn, "USD")


def test_an_empty_hash_object_is_refused_however_spelled(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO price_batch (at, kind, usd_through, usd_stale, hashes, flags)"
            " VALUES ('2026-10-14T12:00:00+00:00', 'refresh', '2025-01-01', 0, '{ }', '{}')"
        )


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE price_batch SET at = 'not a moment at all!'",
        'UPDATE price_batch SET hashes = \'{"coinmetrics": "x"}\'',
    ],
)
def test_a_price_whose_batch_is_damaged_is_refused_t408(conn: sqlite3.Connection, damage: str) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    bypass(conn)  # damage that bypasses the module and the schema
    conn.execute(damage)
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.prices(conn, "USD")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.price_on(conn, date(2025, 1, 1), "USD")


def test_a_price_whose_batch_is_gone_is_refused_not_hidden_t408(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    bypass(conn)  # damage that bypasses the module and the schema
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DELETE FROM price_batch")
    conn.execute("PRAGMA foreign_keys = ON")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.prices(conn, "USD")


@pytest.mark.parametrize(
    "unhashed",
    [
        p("2025-01-01", "93000.12", source="coinmetrics:other"),  # Coin Metrics' family, not a hashed name
        p("2025-01-01", "90000.10", "EUR", "fx", "ecb*coinmetrics:other"),  # a conversion's second part
    ],
)
def test_a_fetched_price_names_a_hashed_source_t303(conn: sqlite3.Connection, unhashed: pr.Price) -> None:
    with pytest.raises(
        pr.PriceStoreError, match=r"^each fetched price's source has its SHA-256 in the refresh$"
    ):
        refresh(conn, unhashed)
    refresh(conn, p("2025-01-01", "90000.10", "EUR", "fx", "ecb*coinmetrics"))  # a conversion's parts
    assert pr.prices(conn, "EUR") == [p("2025-01-01", "90000.10", "EUR", "fx", "ecb*coinmetrics")]


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE price SET price = '1E+999999999'",  # refused before it is parsed, never formatted
        "UPDATE price SET source = 'unhashed'",
    ],
)
def test_a_damaged_price_is_refused_before_it_costs_anything_t408(
    conn: sqlite3.Connection, damage: str
) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    bypass(conn)  # damage that bypasses the module and the schema
    conn.execute(damage)
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.prices(conn, "USD")


@pytest.mark.parametrize("through", ["20250102", "2026-10-15"])
def test_a_damaged_fetch_start_is_refused_t301(conn: sqlite3.Connection, through: str) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    bypass(conn)
    conn.execute("UPDATE price_batch SET usd_through = ?", (through,))
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.fetched_through(conn)


def test_each_batch_is_checked_once_per_read(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    refresh(conn, *(p(f"2025-01-{d:02}", "93000.12") for d in range(1, 21)))
    calls: list[object] = []
    real = pr._stored_batch

    def counting(row: Any) -> pr.Batch:
        calls.append(row)
        return real(row)

    monkeypatch.setattr(pr, "_stored_batch", counting)
    assert len(pr.prices(conn, "USD")) == 20
    assert len(calls) == 1


def test_a_clear_that_matches_nothing_is_refused(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    with pytest.raises(pr.PriceStoreError, match=r"^none of those days has an imported price$"):
        pr.clear_import(conn, [date(2025, 1, 1)], "USD", at=AT)
    assert conn.execute("SELECT count(*) FROM price_batch").fetchone() == (1,)


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE price_batch SET usd_stale = 1 WHERE kind = 'import'",
        'UPDATE price_batch SET hashes = \'{"other": "' + "ab" * 32 + "\"}' WHERE kind = 'import'",
    ],
)
def test_an_import_batch_is_held_to_its_own_rules_on_read_t408(conn: sqlite3.Connection, damage: str) -> None:
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    bypass(conn)
    conn.execute(damage)
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.prices(conn, "USD")


def test_a_price_changes_only_with_a_new_batch_and_batches_stay(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE price SET price = '1.00'")  # the same batch, a new value
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE price_batch SET usd_stale = 1")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM price_batch")


_LAST_REFERENCE = "^the reference rate's last day is the last reference price the refresh stores$"


def test_the_reference_day_is_the_last_reference_price_stored(conn: sqlite3.Connection) -> None:
    with pytest.raises(pr.PriceStoreError, match=_LAST_REFERENCE):
        refresh(conn, p("2025-01-01", "93000.12"), usd_through=date(2025, 1, 5))  # past the cached days
    with pytest.raises(pr.PriceStoreError, match=_LAST_REFERENCE):
        refresh(conn, p("2025-01-01", "93000.12"), usd_through=None, usd_stale=True)


def test_a_damaged_price_is_refused_not_replaced_or_cleared_t408(conn: sqlite3.Connection) -> None:
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    bypass(conn)
    conn.execute("UPDATE price SET source = ''")
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.store_import(conn, [p("2025-01-01", "2.00", method="import", source="csv")], file_hash=HASH, at=AT)
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.clear_import(conn, [date(2025, 1, 1)], "USD", at=AT)


def test_a_source_that_disagrees_with_an_import_is_recorded(conn: sqlite3.Connection) -> None:
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    refresh(conn, p("2025-01-01", "93000.12"))
    last = pr.last_refresh(conn)
    assert last is not None and [(r["price"], r["fetched"]) for r in last.flags["kept_import"]] == [
        ("1.00", "93000.12")
    ]
    assert pr.prices(conn, "USD")[0].price == D("1.00")  # the user's own price stands


def test_a_day_refilled_after_a_clear_is_compared_with_its_last_fetch_t303(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    pr.clear_import(conn, [date(2025, 1, 1)], "USD", at=AT)
    refresh(conn, p("2025-01-01", "99999.99"))  # the source now serves another value
    last = pr.last_refresh(conn)
    assert last is not None and [(r["price"], r["fetched"]) for r in last.flags["revised"]] == [
        ("93000.12", "99999.99")
    ]


@pytest.mark.parametrize("flags", [{"revised": []}, {"kept_import": []}])
def test_a_caller_cant_write_the_modules_own_record(conn: sqlite3.Connection, flags: dict[str, Any]) -> None:
    with pytest.raises(pr.PriceStoreError, match=r"^a refresh's revisions are the module's own record$"):
        refresh(conn, p("2025-01-01", "93000.12"), flags=flags)


def test_a_source_name_has_no_star(conn: sqlite3.Connection) -> None:
    with pytest.raises(pr.PriceStoreError, match=r"^a source's name has no '\*'$"):
        refresh(conn, p("2025-01-01", "93000.12"), hashes={"coinmetrics": HASH, "ecb*x": HASH})


def test_a_fetched_price_is_never_removed_and_never_moves_back(conn: sqlite3.Connection) -> None:
    first = refresh(conn, p("2025-01-01", "93000.12"))
    refresh(conn, p("2025-01-02", "94000.00"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM price WHERE method != 'import'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE price SET batch_id = ?, price = '1.00' WHERE day = '2025-01-02'", (first,))


def test_bitstamps_fill_gives_way_to_the_reference_rate_adr0039(conn: sqlite3.Connection) -> None:
    """Coin Metrics publishes a day late: a refresh fills it with Bitstamp's typical price, and the next
    refresh, which has the reference rate for it, replaces the fill and records that it did."""
    refresh(
        conn, p("2025-01-01", "93000.12"), p("2025-01-02", "94100.00", method="typical", source="bitstamp")
    )
    refresh(conn, p("2025-01-01", "93000.12"), p("2025-01-02", "94000.00"))
    assert pr.price_on(conn, date(2025, 1, 2), "USD") == p("2025-01-02", "94000.00")
    last = pr.last_refresh(conn)
    assert last is not None and [(r["price"], r["method"], r["fetched"]) for r in last.flags["upgraded"]] == [
        ("94100.00", "typical", "94000.00")
    ]
    assert last.flags["revised"] == []
    refresh(conn, p("2025-01-02", "94200.00", method="typical", source="bitstamp"))  # never back to the fill
    assert pr.price_on(conn, date(2025, 1, 2), "USD") == p("2025-01-02", "94000.00")


def test_a_display_price_is_updated_and_recorded(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"), p("2025-01-01", "90000.10", "EUR", "fx", "ecb*coinmetrics"))
    refresh(conn, p("2025-01-01", "93000.12"), p("2025-01-01", "90000.55", "EUR", "fx", "ecb*coinmetrics"))
    assert [x.price for x in pr.prices(conn, "EUR")] == [D("90000.55")]
    last = pr.last_refresh(conn)
    assert last is not None and [r["fetched"] for r in last.flags["display_updated"]] == ["90000.55"]


@pytest.mark.parametrize(
    ("method", "source"),
    [("reference", "bitstamp"), ("typical", "coinmetrics"), ("reference", "ecb*coinmetrics")],
)
def test_a_fetched_price_comes_from_the_source_its_method_names_adr0039(
    conn: sqlite3.Connection, method: str, source: str
) -> None:
    with pytest.raises(
        pr.PriceStoreError, match=r"^a fetched price's source is the one its method names \(ADR 0039\)$"
    ):
        refresh(conn, p("2025-01-01", "93000.12", method=method, source=source))


@pytest.mark.parametrize(
    "flags",
    ["{}", '{"replaced": [{"day": "2025-01-01"}]}'],
)
def test_an_import_batch_keeps_its_record_on_read_t408(conn: sqlite3.Connection, flags: str) -> None:
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    bypass(conn)
    conn.execute("UPDATE price_batch SET flags = ? WHERE kind = 'import'", (flags,))
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.prices(conn, "USD")


def test_an_imported_price_is_removed_only_by_a_recorded_clear(conn: sqlite3.Connection) -> None:
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM price")
    pr.clear_import(conn, [date(2025, 1, 1)], "USD", at=AT)
    assert pr.prices(conn, "USD") == []


def test_a_refresh_over_a_damaged_day_names_the_backup_remedy_t408(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    bypass(conn)
    conn.execute("UPDATE price SET source = ''")
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="restore the user DB from a backup"):
        refresh(conn, p("2025-01-01", "93000.12"))


def test_before_commit_rolls_the_refresh_back(conn: sqlite3.Connection) -> None:
    hashes = {"coinmetrics": HASH}
    rows = [p("2025-01-01", "93000.12")]
    kw: dict[str, Any] = {"usd_through": date(2025, 1, 1), "usd_stale": False, "flags": review(), "at": AT}
    assert pr.store_refresh(conn, rows, hashes=hashes, before_commit=lambda: True, **kw) is None
    assert conn.execute(
        "SELECT (SELECT count(*) FROM price), (SELECT count(*) FROM price_batch)"
    ).fetchone() == (0, 0)


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("SQLITE_FULL", "the user DB can't be used right now; see the log"),
        ("SQLITE_IOERR_FSYNC", "the user DB can't be used right now; see the log"),
        ("SQLITE_CORRUPT", "a stored price is damaged (T-408): restore the user DB from a backup"),
        ("SQLITE_NOTADB", "a stored price is damaged (T-408): restore the user DB from a backup"),
    ],
)
def test_a_failed_commit_is_a_fixed_refusal_with_only_its_code_logged(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: str,
    message: str,
) -> None:
    real = db_transaction

    class failing_commit:
        def __init__(self, c: sqlite3.Connection) -> None:
            self.inner = real(c)

        def __enter__(self) -> None:
            self.inner.__enter__()

        def __exit__(self, kind: Any, exc: Any, tb: Any) -> bool:
            self.inner.__exit__(ValueError, ValueError(), None)  # roll back what was written
            e = sqlite3.OperationalError("disk I/O error at /secret/path")  # as COMMIT fails
            e.sqlite_errorname = code
            raise e

    monkeypatch.setattr(pr, "transaction", failing_commit)
    with pytest.raises(pr.PriceStoreError) as refused:
        refresh(conn, p("2025-01-01", "93000.12"))
    assert str(refused.value) == message
    assert code in caplog.text and "/secret/path" not in caplog.text


def test_a_busy_commit_is_busy(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    real = db_transaction

    class busy_commit:
        def __init__(self, c: sqlite3.Connection) -> None:
            self.inner = real(c)

        def __enter__(self) -> None:
            self.inner.__enter__()

        def __exit__(self, kind: Any, exc: Any, tb: Any) -> bool:
            self.inner.__exit__(ValueError, ValueError(), None)
            e = sqlite3.OperationalError("database is locked")
            e.sqlite_errorname = "SQLITE_BUSY"
            raise e

    monkeypatch.setattr(pr, "transaction", busy_commit)
    with pytest.raises(DbBusy):
        refresh(conn, p("2025-01-01", "93000.12"))


def test_the_refresh_status_is_one_snapshot(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refresh that commits between the status's two reads isn't half seen."""
    refresh(conn, p("2025-01-01", "93000.12"))
    reader = open_reader(open_data_dir(str(tmp_path / "data")))
    real = pr.last_refresh

    def then_a_refresh_commits(c: sqlite3.Connection) -> pr.Batch | None:
        last = real(c)
        refresh(conn, p("2025-01-02", "94000.00"), at=datetime(2026, 10, 15, 12, tzinfo=UTC))  # on the writer
        return last

    monkeypatch.setattr(pr, "last_refresh", then_a_refresh_commits)
    try:
        last, through = pr.refresh_status(reader)
    finally:
        reader.close()
    assert last is not None and (last.usd_through, through) == (date(2025, 1, 1), date(2025, 1, 1))


@pytest.mark.parametrize(
    "damage",
    [
        "json_remove(flags, '$.revised[0].fetched')",  # a revision without what the source now serves
        "json_set(flags, '$.revised[0].extra', 1)",  # a field the module never writes
        "json_set(flags, '$.revised[0].fetched', '0.00')",
    ],
)
def test_a_damaged_revision_record_is_refused_on_read_t408(conn: sqlite3.Connection, damage: str) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    refresh(conn, p("2025-01-01", "93000.99"))  # the source serves another value: a revision
    bypass(conn)
    conn.execute(f"UPDATE price_batch SET flags = {damage} WHERE id = 2")  # noqa: S608 - a constant
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.last_refresh(conn)


@pytest.mark.parametrize(
    ("flags", "ok"),
    [
        (
            review(mismatches=[{"day": "2009-01-03", "reference": "0.01", "typical": "0.01"}]),
            True,
        ),  # the edges
        (review(mismatches=[{"day": "2009-01-02", "reference": "1.00", "typical": "1.00"}]), False),
        (
            review(
                reference_gaps=[
                    {"first": "2025-01-01", "last": "2025-01-02"},
                    {"first": "2025-01-04", "last": "2025-01-05"},
                ]
            ),
            True,
        ),
        (
            review(
                reference_gaps=[
                    {"first": "2025-01-01", "last": "2025-01-02"},
                    {"first": "2025-01-03", "last": "2025-01-05"},
                ]
            ),
            False,
        ),  # touching
        (
            review(
                reference_gaps=[
                    {"first": "2025-01-01", "last": "2025-01-03"},
                    {"first": "2025-01-03", "last": "2025-01-05"},
                ]
            ),
            False,
        ),  # a shared day
        (
            review(
                mismatches=[
                    {"day": "2025-01-02", "reference": "1.00", "typical": "1.00"},
                    {"day": "2025-01-01", "reference": "1.00", "typical": "1.00"},
                ]
            ),
            False,
        ),  # out of order
        (
            review(mismatches=[{"day": "2025-01-01", "reference": "1.00", "typical": "1.00"}] * 2),
            False,
        ),  # a day twice
        (
            review(mismatches=[{"day": "2026-10-14", "reference": "1.00", "typical": "1.00"}]),
            False,
        ),  # the refresh's own day
        (
            review(mismatches=[{"day": "2026-10-13", "reference": "1.00", "typical": "1.00"}]),
            True,
        ),  # the day before
    ],
)
def test_review_records_at_their_bounds(conn: sqlite3.Connection, flags: dict[str, Any], ok: bool) -> None:
    if ok:
        refresh(conn, p("2025-01-01", "93000.12"), flags=flags)
    else:
        with pytest.raises(pr.PriceStoreError):
            refresh(conn, p("2025-01-01", "93000.12"), flags=flags)


# the refresh's revision moved to another kind's list
MOVE = (
    "json_set(flags, '$.{to}', json_array(json(json_extract(flags, '$.revised[0]'))), "
    "'$.revised', json('[]'))"
)


FX = "'ecb*coinmetrics'"  # a conversion's source
FETCHED_FX = f"json_set(flags, '$.revised[0].fetched_method', 'fx', '$.revised[0].fetched_source', {FX})"
STORED_FX = f"json_set(flags, '$.revised[0].method', 'fx', '$.revised[0].source', {FX})"


@pytest.mark.parametrize(
    "damage",
    [
        "json_set(flags, '$.revised[0].fetched_method', 'import')",  # a refresh fetches no import
        "json_set(flags, '$.revised[0].fetched_method', 'bogus')",
        "json_set(flags, '$.revised[0].fetched_source', '')",
        "json_set(flags, '$.revised[0].fetched_source', 'bitstamp:ohlc:btcusd')",  # not its method's source
        # a source the batch didn't hash
        "json_set(flags, '$.revised[0].fetched_source', 'coinmetrics:forged')",
        # a USD price fetched as a conversion
        FETCHED_FX,
        # a USD price stored as a conversion
        STORED_FX,
        "json_set(flags, '$.revised[0].source', 'bitstamp')",  # the stored price's source isn't its method's
        "json_set(flags, '$.revised[0].currency', 'EUR')",  # a USD revision
        "json_set(flags, '$.revised[0].fetched', json_extract(flags, '$.revised[0].price'))",  # no change
        "json_set(flags, '$.revised[0].batch', 9)",  # a later batch than its own
        MOVE.format(to="upgraded"),  # a USD price change that wasn't typical to reference
        MOVE.format(to="kept_import"),  # an import kept, though the stored price wasn't one
        "json_set(flags, '$.upgraded', json_array(json(json_extract(flags, '$.revised[0]'))))",  # a day twice
    ],
)
def test_a_revision_record_follows_its_kinds_rule_on_read_t408(conn: sqlite3.Connection, damage: str) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    refresh(conn, p("2025-01-01", "93000.99"))  # the source serves another value: a revision
    bypass(conn)
    conn.execute(f"UPDATE price_batch SET flags = {damage} WHERE id = 2")  # noqa: S608 - a constant
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.last_refresh(conn)


@pytest.mark.parametrize("record", ["replaced", "removed"])
def test_an_import_or_clear_record_has_exactly_its_fields_t408(conn: sqlite3.Connection, record: str) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    batch = 2
    if record == "removed":
        pr.clear_import(conn, [date(2025, 1, 1)], "USD", at=AT)
        batch = 3
    bypass(conn)
    damage = f"json_set(flags, '$.{record}[0].extra', 1)"
    conn.execute(f"UPDATE price_batch SET flags = {damage} WHERE id = ?", (batch,))  # noqa: S608 - a constant
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.batch(conn, batch)


def test_a_cleared_display_day_refilled_otherwise_reads_back_t303(conn: sqlite3.Connection) -> None:
    """A EUR day fetched, imported over, cleared, then refilled with another value is a display update
    that the store reads back, not damage."""
    eur = "ecb*coinmetrics"
    refresh(conn, p("2025-01-01", "93000.12"), p("2025-01-01", "90000.10", "EUR", "fx", eur))
    imported = [p("2025-01-01", "1.00", "EUR", "import", "csv")]
    pr.store_import(conn, imported, file_hash=HASH, at=AT)
    pr.clear_import(conn, [date(2025, 1, 1)], "EUR", at=AT)
    refresh(conn, p("2025-01-01", "93000.12"), p("2025-01-01", "90000.55", "EUR", "fx", eur))
    last = pr.last_refresh(conn)
    assert last is not None and last.flags["revised"] == []
    assert [(r["currency"], r["fetched"]) for r in last.flags["display_updated"]] == [("EUR", "90000.55")]
    assert [x.price for x in pr.prices(conn, "EUR")] == [D("90000.55")]


def test_a_clear_set_back_on_the_clock_is_refused_t408(conn: sqlite3.Connection) -> None:
    """A clear dated on or before an imported day (a clock moved back) would record a day the read
    refuses: the write is refused instead, naming the clock, and nothing changes."""
    pr.store_import(conn, [p("2025-01-05", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    with pytest.raises(pr.PriceStoreError, match="check the system clock"):
        pr.clear_import(conn, [date(2025, 1, 5)], "USD", at=datetime(2025, 1, 5, 12, tzinfo=UTC))
    assert len(pr.prices(conn, "USD")) == 1
    assert conn.execute("SELECT count(*) FROM price_batch").fetchone() == (1,)


@pytest.mark.parametrize("currency", ["EUR", "GBP"])
def test_every_display_record_a_refresh_writes_reads_back(conn: sqlite3.Connection, currency: str) -> None:
    """A display day kept as the user's import, and another refilled after a clear, both read back."""
    fx = "ecb*coinmetrics"
    refresh(
        conn,
        p("2025-01-01", "93000.12"),
        p("2025-01-01", "1.00", currency, "fx", fx),
        p("2025-01-02", "2.00", currency, "fx", fx),
    )
    imported = [
        p("2025-01-01", "5.00", currency, "import", "csv"),
        p("2025-01-02", "6.00", currency, "import", "csv"),
    ]
    pr.store_import(conn, imported, file_hash=HASH, at=AT)
    pr.clear_import(conn, [date(2025, 1, 2)], currency, at=AT)
    refresh(
        conn,
        p("2025-01-01", "93000.12"),
        p("2025-01-01", "1.50", currency, "fx", fx),
        p("2025-01-02", "2.50", currency, "fx", fx),
    )
    last = pr.last_refresh(conn)
    assert last is not None
    assert [(r["day"], r["currency"]) for r in last.flags["kept_import"]] == [("2025-01-01", currency)]
    assert [(r["day"], r["currency"]) for r in last.flags["display_updated"]] == [("2025-01-02", currency)]
    assert [x.price for x in pr.prices(conn, currency)] == [D("5.00"), D("2.50")]


@pytest.mark.parametrize(
    ("record", "damage"),
    [
        ("replaced", "json_set(flags, '$.extra', 1)"),  # an import records only what it replaced
        ("removed", "json_set(flags, '$.extra', 1)"),
        ("removed", "json_set(flags, '$.currency', 'EUR')"),  # a USD price removed by a EUR clear
        ("removed", "json_set(flags, '$.removed[0].currency', 'EUR')"),
        # a clear removes only imported prices
        (
            "removed",
            "json_set(flags, '$.removed[0].method', 'reference', '$.removed[0].source', 'coinmetrics')",
        ),
    ],
)
def test_an_import_or_clear_record_follows_its_kinds_rule_t408(
    conn: sqlite3.Connection, record: str, damage: str
) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    batch = 2
    if record == "removed":
        pr.clear_import(conn, [date(2025, 1, 1)], "USD", at=AT)
        batch = 3
    bypass(conn)
    conn.execute(f"UPDATE price_batch SET flags = {damage} WHERE id = ?", (batch,))  # noqa: S608 - a constant
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.batch(conn, batch)


def test_a_damaged_import_record_a_refresh_reads_names_the_backup_t408(conn: sqlite3.Connection) -> None:
    """A refresh refilling a cleared day reads the import batch that replaced its last fetch: damage
    there is refused as damage, with the backup remedy, and nothing is stored."""
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    pr.clear_import(conn, [date(2025, 1, 1)], "USD", at=AT)
    bypass(conn)
    conn.execute("UPDATE price_batch SET flags = json_set(flags, '$.replaced[0].price', '0.00') WHERE id = 2")
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        refresh(conn, p("2025-01-01", "93000.99"))
    assert conn.execute("SELECT count(*) FROM price_batch").fetchone() == (3,)


def test_a_write_of_its_own_day_or_later_names_the_clock_t408(conn: sqlite3.Connection) -> None:
    """A batch records only complete days, before its own UTC date: a refresh or an import of that day
    or later is refused up front, as is a clear removing such a day, and nothing is stored. The bound
    is the moment's UTC date, whatever its offset."""
    east = datetime(2026, 10, 15, 1, tzinfo=timezone(timedelta(hours=5)))  # 2026-10-14 in UTC
    for at in (AT, east):
        for day in ("2026-10-14", "2026-10-15"):
            with pytest.raises(pr.PriceStoreError, match="check the system clock"):
                refresh(conn, p(day, "93000.12"), at=at)
            with pytest.raises(pr.PriceStoreError, match="check the system clock"):
                pr.store_import(conn, [p(day, "1.00", method="import", source="csv")], file_hash=HASH, at=at)
    assert conn.execute("SELECT count(*) FROM price_batch").fetchone() == (0,)
    refresh(conn, p("2026-10-13", "93000.12"), at=east)  # the day before the batch's own is complete
    pr.store_import(conn, [p("2026-10-13", "1.00", method="import", source="csv")], file_hash=HASH, at=east)
    with pytest.raises(pr.PriceStoreError, match="check the system clock"):  # a clock set back
        pr.clear_import(conn, [date(2026, 10, 13)], "USD", at=datetime(2026, 10, 13, 12, tzinfo=UTC))
    # a named day without an imported price is left as it is, even the batch's own
    assert pr.clear_import(conn, [date(2026, 10, 13), date(2026, 10, 14)], "USD", at=east) == 3
    assert pr.price_on(conn, date(2026, 10, 13), "USD") is None


@pytest.mark.parametrize(
    ("batch", "damage"),
    [
        # a fetched price recorded as the user's own
        (2, "json_set(flags, '$.replaced[0].method', 'import')"),
        (
            2,
            "json_set(flags, '$.replaced[0].source', 'coinmetrics:forged')",
        ),  # a source its batch didn't hash
        (4, "json_set(flags, '$.replaced[0].batch', 3)"),  # a clear writes no price
        (4, "json_set(flags, '$.replaced[0].batch', 2)"),  # a fetched price an import didn't write
    ],
)
def test_a_record_holds_to_the_batch_it_names_t303(conn: sqlite3.Connection, batch: int, damage: str) -> None:
    refresh(conn, p("2025-01-01", "93000.12"), p("2025-01-02", "93000.12"))
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    pr.clear_import(conn, [date(2025, 1, 1)], "USD", at=AT)
    pr.store_import(conn, [p("2025-01-02", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    assert pr.batch(conn, batch) is not None  # undamaged, it reads back
    bypass(conn)
    conn.execute(f"UPDATE price_batch SET flags = {damage} WHERE id = ?", (batch,))  # noqa: S608 - a constant
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.batch(conn, batch)


def test_a_revision_holds_to_the_batch_it_names_t303(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    refresh(conn, p("2025-01-01", "93000.99"))  # a revision of batch 1's price
    bypass(conn)
    conn.execute(
        "UPDATE price_batch SET flags = json_set(flags, '$.revised[0].source', 'coinmetrics:x') WHERE id = 2"
    )
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.last_refresh(conn)


def test_a_record_whose_batch_is_gone_is_refused_t408(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    bypass(conn)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DELETE FROM price_batch WHERE id = 1")  # the refresh the import's record names
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.batch(conn, 2)


@pytest.mark.parametrize("write", ["refresh", "import", "clear"])
def test_a_write_whose_record_wouldnt_read_back_is_refused_t408(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """The write checks its record with the read's own rules before the commit: a record the read
    would refuse refuses the write, and nothing is stored."""
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(conn, [p("2025-01-02", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)

    real = pr._check_flags

    def refuse(kind: str, flags: dict[str, Any], *, batch_id: int, **kw: Any) -> None:
        if batch_id == 3:  # the new batch's own record; the earlier batches it reads stay checked
            raise pr.PriceStoreError("refused")
        real(kind, flags, batch_id=batch_id, **kw)

    monkeypatch.setattr(pr, "_check_flags", refuse)
    with pytest.raises(pr.PriceStoreError, match="can't read back"):
        if write == "refresh":
            refresh(conn, p("2025-01-03", "93000.12"))
        elif write == "import":
            pr.store_import(
                conn, [p("2025-01-01", "2.00", method="import", source="csv")], file_hash=HASH, at=AT
            )
        else:
            pr.clear_import(conn, [date(2025, 1, 2)], "USD", at=AT)
    monkeypatch.undo()
    assert conn.execute("SELECT count(*) FROM price_batch").fetchone() == (2,)
    assert [(x.day.isoformat(), str(x.price)) for x in pr.prices(conn, "USD")] == [
        ("2025-01-01", "93000.12"),
        ("2025-01-02", "1.00"),
    ]


def test_a_damaged_import_batch_refuses_any_refresh_t408(conn: sqlite3.Connection) -> None:
    """Every import batch is checked whole on a refresh, even one whose days it doesn't touch."""
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    bypass(conn)
    conn.execute("UPDATE price_batch SET flags = json_set(flags, '$.replaced[0].price', '0.00') WHERE id = 2")
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        refresh(conn, p("2025-03-01", "93000.12"))


FORGED = (
    "UPDATE price_batch SET flags = json_set(flags, '$.{list}[0].source', 'coinmetrics:forged') WHERE id = 2"
)


def test_a_record_naming_a_damaged_batch_is_refused_t408(conn: sqlite3.Connection) -> None:
    """The batch a record names is checked whole: a hash that isn't a SHA-256 is damage there too."""
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    bypass(conn)
    conn.execute("UPDATE price_batch SET hashes = json_set(hashes, '$.coinmetrics', 'x') WHERE id = 1")
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.batch(conn, 2)


def test_a_record_of_a_day_its_batch_couldnt_price_is_refused_t408(conn: sqlite3.Connection) -> None:
    """A record's day is before the UTC date of the batch it names, as a stored price's is."""
    refresh(conn, p("2025-01-01", "93000.12"), at=datetime(2025, 6, 1, tzinfo=UTC))
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    bypass(conn)
    conn.execute(
        "UPDATE price_batch SET flags = json_set(flags, '$.replaced[0].day', '2025-07-01') WHERE id = 2"
    )
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.batch(conn, 2)


def test_a_served_price_whose_batch_records_fail_is_refused_t408(conn: sqlite3.Connection) -> None:
    """Prices are served only from a batch whose records hold: `prices` and `price_on` check it too."""
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    bypass(conn)
    conn.execute(FORGED.format(list="replaced"))
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.prices(conn, "USD")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.price_on(conn, date(2025, 1, 1), "USD")


def test_the_fetch_start_comes_from_a_batch_whose_records_hold_t301(conn: sqlite3.Connection) -> None:
    refresh(conn, p("2025-01-01", "93000.12"))
    refresh(conn, p("2025-01-01", "93000.99"))  # a revision; this batch gives the fetch start
    bypass(conn)
    conn.execute(FORGED.format(list="revised"))
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        pr.fetched_through(conn)


def test_a_refresh_reads_import_batches_whose_records_hold_t408(conn: sqlite3.Connection) -> None:
    """The import batches a refresh reads to refill a cleared day are checked with their records."""
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(conn, [p("2025-01-01", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    pr.clear_import(conn, [date(2025, 1, 1)], "USD", at=AT)
    bypass(conn)
    conn.execute(FORGED.format(list="replaced"))
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(pr.PriceStoreError, match="damaged"):
        refresh(conn, p("2025-01-01", "93000.99"))
    assert conn.execute("SELECT count(*) FROM price_batch").fetchone() == (3,)


@pytest.mark.parametrize("write", ["refresh", "import", "clear"])
def test_a_write_whose_records_wouldnt_hold_is_refused_t408(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """The write checks its record against the batches it names before the commit, as the read does."""
    refresh(conn, p("2025-01-01", "93000.12"))
    pr.store_import(conn, [p("2025-01-02", "1.00", method="import", source="csv")], file_hash=HASH, at=AT)
    real = pr._provenance

    def refuse(c: sqlite3.Connection, kind: str, flags: Any) -> None:
        if c.execute("SELECT max(id) FROM price_batch").fetchone() == (3,):  # the new batch's own record
            raise pr.PriceStoreError("refused")
        real(c, kind, flags)

    monkeypatch.setattr(pr, "_provenance", refuse)
    with pytest.raises(pr.PriceStoreError, match="can't read back"):
        if write == "refresh":
            refresh(conn, p("2025-01-03", "93000.12"))
        elif write == "import":
            pr.store_import(
                conn, [p("2025-01-01", "2.00", method="import", source="csv")], file_hash=HASH, at=AT
            )
        else:
            pr.clear_import(conn, [date(2025, 1, 2)], "USD", at=AT)
    monkeypatch.undo()
    assert conn.execute("SELECT count(*) FROM price_batch").fetchone() == (2,)
