"""Coin tracing's records, for the API: wallet tracking starts, lot links (ADR 0041 §1, §4, §5) and
the user's block time overrides (ADR 0046 §6, `storage.block_times`; THREAT_MODEL T-403, T-408).

Every change goes through `storage.tracing`, which writes it with its change-log row in one transaction,
at the app's clock (`change_log.now()`), read once the writer's lock is held, so two writes' times are
in the order they were written (T-508). A link added here is the user's own (`source` `user`). Reads
open a reader and hold one read transaction, so a read of several statements sees one snapshot
(architecture §3). An unknown event is `NotFound`; a refusal is `ImportRefused` with the storage layer's
fixed message, which names the field and never the value (T-403), and a damaged stored row keeps its
T-408 message with the remedy; a busy DB is `Busy`. These are the event service's error types, which the
API maps to 404, 422 and 503. SQLite's own errors reach here only as storage's fixed messages
(`storage.tracing.writing` and `snapshot`).

Not here: the checks that need the chain cache (that a linked output exists, is the wallet's and holds
its links) and handing the wallets to the engine (#293).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime

from coinacct.services.graph import NotFound
from coinacct.services.imports import ImportRefused, db_errors
from coinacct.storage import block_times, change_log, tracing
from coinacct.storage.block_times import BlockTime
from coinacct.storage.db import Connection
from coinacct.storage.events import EventError, EventNotFound, read_event
from coinacct.storage.tracing import MAX_VOUT, Link, Linked, TracingError, TrackingStart

__all__ = ["MAX_VOUT", "BlockTime", "Linked", "Tracing", "TrackingStart"]  # what the API builds and reads


class Tracing:
    """What the API's tracking-start and link routes call."""

    def __init__(
        self,
        writer: Connection,
        open_reader: Callable[[], Connection],
        now: Callable[[], str] = change_log.now,
    ) -> None:
        self._writer, self._open_reader, self._now = writer, open_reader, now

    def tracking_starts(self) -> dict[int, TrackingStart]:
        """Every tracking start, by account id. A damaged one is storage's T-408 refusal."""
        with _refused(), self._snapshot() as reader:
            return tracing.tracking_starts(reader)

    def set_tracking_start(self, account: int, start: datetime) -> None:
        """Set or replace account `account`'s tracking start; it can't be later than now."""
        with _refused(), tracing.writing(self._writer):  # the clock is read under the writer's lock (T-508)
            tracing.set_tracking_start(self._writer, account, start, at=self._now())

    def clear_tracking_start(self, account: int) -> None:
        """Clear account `account`'s tracking start; an unknown or not self-custody account is refused."""
        with _refused(), tracing.writing(self._writer):
            tracing.clear_tracking_start(self._writer, account, at=self._now())

    def links(self, event_id: int) -> tuple[Linked, ...]:
        """Event `event_id`'s links, from one snapshot; an unknown event is `NotFound`."""
        with _refused(), self._snapshot() as reader:
            read_event(reader, event_id)  # an unknown event: 404, though it would have no links
            # storage reads the event again, to check the links against it: expected, in one snapshot
            return tracing.links(reader, event_id)

    def add_link(self, event_id: int, txid: str, vout: int, sats: int) -> None:
        with _refused(), tracing.writing(self._writer):
            tracing.add_link(self._writer, event_id, Link(txid, vout, sats, "user"), at=self._now())

    def remove_link(self, event_id: int, txid: str, vout: int) -> None:
        with _refused(), tracing.writing(self._writer):
            tracing.remove_link(self._writer, event_id, txid, vout, at=self._now())

    def block_times(self) -> list[block_times.Held]:
        """Every block time override that holds, by id, with its transaction's cached block time and
        whether it applies there (#479)."""
        with _refused(), self._snapshot() as reader:
            return block_times.held(reader)

    def set_block_time(self, txid: str, at: datetime) -> int:
        """Give cached transaction `txid` the time `at` in place of its block's (ADR 0046 §6): the new
        override's id. Refused unless it is cached, confirmed, and `at` within two hours of its block's
        time; one that holds is withdrawn in the same transaction."""
        if at.microsecond:
            raise ImportRefused("a block time override is in whole seconds")
        with _refused(), tracing.writing(self._writer):
            return block_times.set_block_time(self._writer, txid, at, made_at=self._now())

    def withdraw_block_time(self, override_id: int) -> None:
        with _refused(), tracing.writing(self._writer):
            block_times.withdraw_block_time(self._writer, override_id, at=self._now())

    @contextmanager
    def _snapshot(self) -> Iterator[Connection]:
        reader = self._open_reader()
        try:
            with tracing.snapshot(reader):  # one snapshot for every statement of the read (architecture §3)
                yield reader
        finally:
            reader.close()


@contextmanager
def _refused() -> Iterator[None]:
    with db_errors():
        try:
            yield
        except EventNotFound:
            raise NotFound from None
        except (EventError, TracingError) as e:  # fixed messages, never a value (T-403, T-408)
            raise ImportRefused(str(e)) from None
