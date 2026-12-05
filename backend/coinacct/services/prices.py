"""A price refresh: every source downloaded, parsed and checked (PLAN §6, ADR 0039; THREAT_MODEL
T-301, T-303, T-304).

The user starts it (manual trigger); it runs as a job on the job worker (architecture §3). Every
source and every pair is always fetched, the same requests for every user (T-301). Nothing is
stored here: the result carries the prices, the review flags and each source's content hash, for the
storage slice to write in one transaction, or not at all if any source failed (T-304).
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final

from coinacct.prices import DailyPrice, Gap, Mismatch, Outlier, check, combine, fetch, mismatches
from coinacct.prices.bitstamp import OHLC_SOURCE
from coinacct.prices.coinmetrics import FIRST_DAY
from coinacct.prices.coinmetrics import SOURCE as REFERENCE_SOURCE
from coinacct.prices.fetch import Cancelled, Proxy
from coinacct.prices.fx import DISPLAY, ECB_SOURCE, to_display

# The reference rate's last priced day may be at most this far before the refresh's first incomplete
# day; further back, or no day at all, is flagged stale: a source that stopped early, or came back
# empty, must not pass unnoticed (T-303, T-304). A review flag, not a refusal. It is computed on the
# reference series before Bitstamp's price fills its gaps, so a stopped rate can't hide behind the fill
# (ADR 0039).
STALE_USD: Final = timedelta(days=7)


@dataclass(frozen=True)
class Refreshed:
    """One refresh's result. `usd` is the tax series: Coin Metrics' reference rate, with Bitstamp's
    typical price on the days the rate lacks (ADR 0039). `mismatches` are the days the two part by more
    than the check allows (T-303). `reference_gaps` are the requested days the rate itself lacks (from
    its first day to the last complete one), and `reference_outliers` its own day-over-day jumps, so a
    feed that drops days, starts late or jumps can't hide behind Bitstamp's fill. `display` holds each
    display currency's series, Bitstamp's own pair where it traded and the ECB conversion of USD
    elsewhere. `hashes` maps each source to the SHA-256 of what was fetched (T-303). `usd_through` is
    the reference rate's last priced day (None if there is none), and `usd_stale` says it is more than
    STALE_USD before the refresh's first incomplete day."""

    usd: list[DailyPrice]
    mismatches: list[Mismatch]
    reference_gaps: list[Gap]
    reference_outliers: list[Outlier]
    display: dict[str, list[DailyPrice]]
    gaps: dict[str, list[Gap]]
    outliers: dict[str, list[Outlier]]
    hashes: dict[str, str]
    usd_through: date | None
    usd_stale: bool


def refresh(
    proxy: Proxy | None, cancelled: threading.Event, today: Callable[[], date] | None = None
) -> Refreshed | None:
    """Download and check everything. Days from `today` (the UTC date) on are partial, so left out.
    Any failure raises FetchError or PriceError before anything is returned (T-304). A cancel (asked
    before each download and during every read) returns None, so the job worker records the job as
    cancelled, not failed."""
    if cancelled.is_set():  # before anything: not even the first connection
        return None
    try:
        return _refresh(proxy, cancelled.is_set, (today or _utc_today)())
    except Cancelled:
        return None


def _refresh(proxy: Proxy | None, stop: Callable[[], bool], complete_before: date) -> Refreshed:
    typical: dict[str, list[DailyPrice]] = {}
    hashes: dict[str, str] = {}
    for currency in ("USD", *DISPLAY):
        typical[currency], hashes[f"{OHLC_SOURCE}:btc{currency.lower()}"] = fetch.download_ohlc(
            currency, complete_before, proxy, stop
        )
    rates, hashes[ECB_SOURCE] = fetch.download_ecb(proxy, stop)
    reference, hashes[REFERENCE_SOURCE] = fetch.download_reference(complete_before, proxy, stop)
    usd = combine(reference, typical["USD"])
    flagged = mismatches(reference, typical["USD"])
    converted = to_display(usd, rates)
    display = {c: _prefer(typical[c], [p for p in converted if p.currency == c]) for c in DISPLAY}
    gaps: dict[str, list[Gap]] = {}
    outliers: dict[str, list[Outlier]] = {}
    for currency, series in (("USD", usd), *display.items()):
        gaps[currency], outliers[currency] = check(series)
    through = reference[-1].day if reference else None
    stale = usd_stale(through, complete_before)
    inner, reference_outliers = check(reference)
    reference_gaps = _covering(inner, reference, FIRST_DAY, complete_before - timedelta(days=1))
    return Refreshed(
        usd, flagged, reference_gaps, reference_outliers, display, gaps, outliers, hashes, through, stale
    )


def usd_stale(through: date | None, complete_before: date) -> bool:
    """Whether the reference rate's last priced day `through` is stale against `complete_before`, the
    first incomplete day (a refresh's UTC date, or today's for the status route): more than STALE_USD
    before it, or no day at all."""
    return through is None or complete_before - through > STALE_USD


def _covering(inner: list[Gap], series: Sequence[DailyPrice], first: date, last: date) -> list[Gap]:
    """The series' gaps over every requested day, `first` to `last`: those between priced days, and the
    days missing before its first and after its last (all of them if it is empty), so a history that
    starts late or ends early shows, though Bitstamp fills it."""
    if not series:
        return [Gap(first, last)] if first <= last else []
    head = [Gap(first, series[0].day - timedelta(days=1))] if series[0].day > first else []
    tail = [Gap(series[-1].day + timedelta(days=1), last)] if series[-1].day < last else []
    return [*head, *inner, *tail]


def _prefer(market: Sequence[DailyPrice], converted: Sequence[DailyPrice]) -> list[DailyPrice]:
    """By day: the pair's own market price where there is one, else the converted one."""
    best = {p.day: p for p in converted}
    best.update({p.day: p for p in market})
    return [best[d] for d in sorted(best)]


def _utc_today() -> date:
    return datetime.now(UTC).date()
