"""The user's settings, for the API (PLAN §2; THREAT_MODEL T-207, T-403, T-408, T-503).

Reads open a reader and hold one read transaction, so the settings read together come from one snapshot
(architecture §3). A write goes through `storage.settings`, which checks the value first. As there, a
change isn't in the change log; a report embeds the settings it used instead (PLAN §8, T-503). A refusal
is `ImportRefused` with the storage layer's fixed message, which states the rule and never the value
(T-403), and a damaged stored setting keeps its T-408 message with the remedy; a busy DB is `Busy`.
These are the other services' error types, which the API maps to 422 and 503.

Served so far: the time zone (read only), the confirmation threshold (T-207, T-506) and how a price
refresh reaches the sources (`price_proxy`: direct, or a SOCKS5 proxy on loopback; ADR 0039, T-302). A
proxy is checked by the price downloader's own rule (`prices.fetch.Proxy`) as well as storage's, when
set and again when a refresh reads it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from coinacct.prices.fetch import FetchError, Proxy
from coinacct.services.imports import ImportRefused, db_errors
from coinacct.storage import settings
from coinacct.storage.db import Connection
from coinacct.storage.settings import DIRECT, PriceProxy

__all__ = ["DIRECT", "NotChosen", "PriceProxy", "Settings", "Values"]


@dataclass(frozen=True, slots=True)
class Values:
    """The settings the API shows, from one snapshot."""

    time_zone: str
    confirmations: int
    price_proxy: PriceProxy | None  # None: not chosen yet (ADR 0039), or damaged
    # The damaged stored choice's fixed message with its remedy (T-408), or None. Reported beside the
    # other settings rather than refusing the read, so the view can still offer the choice again.
    price_proxy_error: str | None = None


class Settings:
    """What the API's settings routes call."""

    def __init__(self, writer: Connection, open_reader: Callable[[], Connection]) -> None:
        self._writer, self._open_reader = writer, open_reader

    def values(self) -> Values:
        """The settings, with their defaults where unset. A damaged time zone or confirmation threshold
        is storage's T-408 refusal of the whole read; a damaged price proxy choice is reported as
        `price_proxy_error` instead, beside the others."""
        with _refused():
            reader = self._open_reader()
            try:
                with settings.snapshot(reader):
                    time_zone = settings.time_zone_name(reader)
                    threshold = settings.confirmations(reader)
                    try:
                        proxy = settings.price_proxy(reader)
                    except settings.SettingsError:  # damaged: its own field, not the whole read (T-408)
                        return Values(time_zone, threshold, None, settings.DAMAGED_PROXY)
                    return Values(time_zone, threshold, proxy)
            finally:
                reader.close()

    def set_confirmations(self, value: int) -> None:
        """Set the confirmation threshold, from 1 to 100."""
        with _refused(), settings.refusals():
            settings.set_confirmations(self._writer, value)

    def set_price_proxy(self, proxy: PriceProxy) -> None:
        """Set how a price refresh reaches the sources: `DIRECT`, or a SOCKS5 proxy on loopback."""
        _downloaders(proxy)
        with _refused(), settings.refusals():
            settings.set_price_proxy(self._writer, proxy)

    def refresh_proxy(self) -> Proxy | None:
        """For a refresh: the downloader's `Proxy`, or None for direct. `NotChosen` while the user hasn't
        chosen (ADR 0039: no refresh until they have); a damaged stored choice is the T-408 refusal."""
        with _refused():
            reader = self._open_reader()
            try:
                with settings.snapshot(reader):
                    stored = settings.price_proxy(reader)
            finally:
                reader.close()
        if stored is None:
            raise NotChosen("choose how to reach the price sources first")
        try:
            return _downloaders(stored)
        except ImportRefused:
            raise ImportRefused(settings.DAMAGED_PROXY) from None


class NotChosen(Exception):
    """The user hasn't chosen how a price refresh reaches the sources yet (ADR 0039)."""


def _downloaders(proxy: PriceProxy) -> Proxy | None:
    """The price downloader's own check of a choice (loopback only, T-302): its `Proxy`, or None for
    direct. A refusal is a fixed message that never repeats the value (T-403)."""
    if not isinstance(proxy, PriceProxy):
        raise ImportRefused(settings.PROXY_RULE)
    if proxy == DIRECT:
        return None
    if proxy.mode != "socks5" or proxy.host is None or proxy.port is None:
        raise ImportRefused(settings.PROXY_RULE)
    try:
        return Proxy(proxy.host, proxy.port)
    except FetchError:
        raise ImportRefused(settings.PROXY_RULE) from None


@contextmanager
def _refused() -> Iterator[None]:
    with db_errors():
        try:
            yield
        except settings.SettingsError as e:  # fixed messages, never a value (T-403, T-408)
            raise ImportRefused(str(e)) from None
