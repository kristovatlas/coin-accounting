"""The price cache: a refresh's result or the user's CSV, stored (PLAN §6, M5; ADR 0039; THREAT_MODEL
T-301, T-303, T-304).

- **A refresh** (`PriceCache.refresh`) downloads and checks every source (`services.prices.refresh`),
  then stores every series it returned in one batch with each source's SHA-256, the reference rate's
  last day and staleness, and the review flags as plain data (`storage.prices.store_refresh`). A
  failure anywhere stores nothing (T-304); a cancel, even one that arrives while the batch is being
  stored, stores nothing and returns None (the batch commits only after a last check). A cancel that
  arrives after that commit loses to it: the job wiring must report such a job done, not cancelled.
  It runs as a job on the job worker (architecture §3): `services.price_jobs` queues it and keeps its
  outcome, with a refusal's fixed message (the job worker keeps only an error's class), so a
  stored-data refusal still names its remedy. `PriceReader` serves the read routes; the CSV upload
  route is still to come (#352).
- **An import** (`PriceCache.import_csv`) parses the user's file (`prices.csv_import`), refuses it
  whole on any bad row, and stores it with the file's SHA-256 (T-303).
- The clock is the caller's: `now` gives the batch's moment, and its UTC date bounds which days are
  complete. `PriceReader.stale_today` uses its own `now` to say whether the reference rate is stale as
  of today, by the rule a refresh applies (`services.prices.usd_stale`), not as of the last refresh.

Refusals are `ImportRefused` with a fixed message: the parsers' and storage's own messages never
repeat a value, and a stored-data refusal names its remedy (T-408).
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast

from coinacct.prices import DailyPrice, PriceError, content_hash, csv_import
from coinacct.prices.fetch import Proxy
from coinacct.services import prices as price_service
from coinacct.services.imports import ImportRefused, db_errors
from coinacct.storage import prices as store
from coinacct.storage.db import Connection


def _plain(value: object) -> object:
    """A review flag as JSON's plain data: days as ISO text, amounts as decimal text."""
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def flags_of(r: price_service.Refreshed) -> dict[str, Any]:
    """A refresh's review flags (T-303), as stored with its batch."""
    return {
        "mismatches": [_plain(asdict(m)) for m in r.mismatches],
        "reference_gaps": [_plain(asdict(g)) for g in r.reference_gaps],
        "reference_outliers": [_plain(asdict(o)) for o in r.reference_outliers],
        "gaps": {c: [_plain(asdict(g)) for g in gs] for c, gs in r.gaps.items()},
        "outliers": {c: [_plain(asdict(o)) for o in os] for c, os in r.outliers.items()},
    }


def _stored(prices: Sequence[DailyPrice]) -> list[store.Price]:
    return [store.Price(p.day, cast(store.Currency, p.currency), p.price, p.method, p.source) for p in prices]


def _moment(now: Callable[[], datetime]) -> datetime:
    """The batch's moment, refused before any download or parse if it has no zone: its UTC date bounds
    the complete days."""
    moment = now()
    if not isinstance(moment, datetime) or moment.utcoffset() is None:
        raise ImportRefused("the price cache needs a timezone-aware time")
    return moment


class PriceCache:
    """The price cache over the app's writer connection."""

    def __init__(
        self,
        conn: Connection,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        refresh: Callable[..., price_service.Refreshed | None] = price_service.refresh,
    ) -> None:
        self._conn = conn
        self._now = now
        self._refresh = refresh

    def refresh(self, proxy: Proxy | None, cancelled: threading.Event) -> int | None:
        """Download, check and store every source; the batch's id, or None if cancelled."""
        moment = _moment(self._now)
        result = self._refresh(proxy, cancelled, lambda: moment.astimezone(UTC).date())
        if result is None or cancelled.is_set():
            return None
        rows = _stored(result.usd) + [p for series in result.display.values() for p in _stored(series)]
        with _refusals():
            return store.store_refresh(
                self._conn,
                rows,
                hashes=result.hashes,
                usd_through=result.usd_through,
                usd_stale=result.usd_stale,
                flags=flags_of(result),
                at=moment,
                before_commit=cancelled.is_set,  # a cancel while storing rolls the whole batch back
            )

    def import_csv(self, data: bytes) -> int:
        """Store the user's price CSV whole, with its SHA-256; the batch's id."""
        moment = _moment(self._now)
        try:
            series = csv_import.parse(data, moment.astimezone(UTC).date())
        except PriceError:
            raise ImportRefused(
                "the price file can't be used: check it against the documented format"
            ) from None
        rows = [p for s in series.values() for p in _stored(s)]
        with _refusals():
            return store.store_import(self._conn, rows, file_hash=content_hash(data), at=moment)


class PriceReader:
    """The cached prices and the last refresh, read from a reader connection (architecture §3), for
    the API's price routes."""

    def __init__(
        self, open_reader: Callable[[], Connection], now: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._open_reader = open_reader
        self._now = now

    def stale_today(self, through: date | None) -> bool:
        """Whether the reference rate's last priced day `through` is stale as of today's UTC date, by
        the rule a refresh applies to the day it runs (`services.prices.usd_stale`)."""
        return price_service.usd_stale(through, _moment(self._now).astimezone(UTC).date())

    def prices(self, currency: str) -> list[store.Price]:
        """Every cached price in `currency`, by day; each names the batch that wrote it."""
        with _refusals():
            reader = self._open_reader()
            try:
                return store.prices(reader, currency)
            finally:
                reader.close()

    def status(self) -> tuple[store.Batch | None, date | None]:
        """The last refresh's batch and the reference rate's last day any refresh priced, from one
        snapshot. Storage checks each refresh batch's whole record as it reads it, so a damaged review
        flag is refused, never read as nothing to review (T-303, T-408)."""
        with _refusals():
            reader = self._open_reader()
            try:
                last, through = store.refresh_status(reader)
            finally:
                reader.close()
        return last, through


@contextmanager
def _refusals() -> Iterator[None]:
    """Storage's refusals, with their fixed messages, and a busy DB, as the services' (`db_errors`)."""
    with db_errors():
        try:
            yield
        except store.PriceStoreError as e:  # its fixed message never repeats a value (T-408)
            raise ImportRefused(str(e)) from None


__all__ = ["PriceCache", "PriceReader", "flags_of"]
