"""The user's settings, for the API (PLAN §2; THREAT_MODEL T-207, T-403, T-408, T-503).

Reads open a reader and hold one read transaction, so the settings read together come from one snapshot
(architecture §3). A write goes through `storage.settings`, which checks the value first. As there, a
change isn't in the change log; a report embeds the settings it used instead (PLAN §8, T-503). A refusal
is `ImportRefused` with the storage layer's fixed message, which states the rule and never the value
(T-403), and a damaged stored setting keeps its T-408 message with the remedy; a busy DB is `Busy`.
These are the other services' error types, which the API maps to 422 and 503.

Served so far: the time zone (read only) and the confirmation threshold (T-207, T-506).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from coinacct.services.imports import ImportRefused, db_errors
from coinacct.storage import settings
from coinacct.storage.db import Connection

__all__ = ["Settings", "Values"]


@dataclass(frozen=True, slots=True)
class Values:
    """The settings the API shows, from one snapshot."""

    time_zone: str
    confirmations: int


class Settings:
    """What the API's settings routes call."""

    def __init__(self, writer: Connection, open_reader: Callable[[], Connection]) -> None:
        self._writer, self._open_reader = writer, open_reader

    def values(self) -> Values:
        """The settings, with their defaults where unset. A damaged one is storage's T-408 refusal."""
        with _refused():
            reader = self._open_reader()
            try:
                with settings.snapshot(reader):
                    return Values(settings.time_zone_name(reader), settings.confirmations(reader))
            finally:
                reader.close()

    def set_confirmations(self, value: int) -> None:
        """Set the confirmation threshold, from 1 to 100."""
        with _refused(), settings.refusals():
            settings.set_confirmations(self._writer, value)


@contextmanager
def _refused() -> Iterator[None]:
    with db_errors():
        try:
            yield
        except settings.SettingsError as e:  # fixed messages, never a value (T-403, T-408)
            raise ImportRefused(str(e)) from None
