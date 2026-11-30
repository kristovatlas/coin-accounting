"""Tagging from the graph: whose an address is, and whether a transaction is a mix (PLAN §4, M3's
"tagging side panel" and "mixing flag"; THREAT_MODEL T-408, T-504, T-703).

Every change goes through `storage.tags`, which writes it with its change-log row in one transaction.
The time recorded is the app's clock, in UTC. A newly tagged address is scanned like an imported one:
the chain jobs are asked for a sync (`services.imports.Imports.request_sync`).

Errors map as for the import routes: the schema's refusals are `ImportRefused` with a fixed message,
a busy DB is `Busy`, and a private key in a label or address text is refused before it reaches the DB.
An address text must be an address of the recorded chain that pays to the script it is stored with,
as for an import; its normal form is stored, replacing any text stored before.
"""

from __future__ import annotations

import datetime
from collections.abc import Callable, Sequence
from typing import Final

from coinacct.domain.addresses import AddressError, parse_address
from coinacct.domain.keys import refuse_private
from coinacct.doxx.cospend import COSPEND_LIMIT, Candidate, Suggestion
from coinacct.services.graph import Graph
from coinacct.services.imports import ImportRefused, Imports, db_errors
from coinacct.storage import overrides, tags
from coinacct.storage.chain_state import recorded_chain
from coinacct.storage.db import Connection
from coinacct.storage.tags import Change

REJECTIONS_PAGE: Final = COSPEND_LIMIT  # holding rejections per page of the list (T-205)


def _suggested(
    graph: Graph, txid: str, blockhash: str | None, script_hex: str, entity_id: int
) -> tuple[Suggestion, Candidate, tags.SuggestionGuard]:
    """The suggestion of `script_hex` in `txid` as the heuristic makes it now, its candidate
    `entity_id`, and the guard the write checks again (`storage.tags.SuggestionGuard`)."""
    view = graph.tx(txid, blockhash)
    if view.blockhash is None or view.cospend is None:
        raise ImportRefused("that address isn't suggested for this transaction")
    found = next((s for s in view.cospend.suggestions if s.script_hex == script_hex), None)
    if found is None:
        raise ImportRefused("that address isn't suggested for this transaction")
    candidate = next((c for c in view.cospend.candidates if c.entity_id == entity_id), None)
    if candidate is None:
        raise ImportRefused("that owner isn't one this address was co-spent with")
    # Every input's owner as the suggestion saw it (none for an unrecorded one): a retag of any of
    # them meanwhile, even to another owner, changes what the user chose from.
    anchors = tuple(
        (
            i.script_hex,
            None if i.owner is None else i.owner.entity_id,
            None if i.owner is None else i.owner.tax_account_id,
        )
        for i in view.inputs
        if i.script_hex and i.script_hex != script_hex
    )
    return found, candidate, tags.SuggestionGuard(view.txid, view.blockhash, view.mixing, anchors)


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


class Tagging:
    """What the API's tag routes call."""

    def __init__(
        self,
        writer: Connection,
        open_reader: Callable[[], Connection],
        imports: Imports,
        now: Callable[[], str] = _now,
    ) -> None:
        self._writer, self._open_reader, self._imports, self._now = writer, open_reader, imports, now

    def tag_address(  # noqa: PLR0913 - the script and the tag's fields
        self,
        script_hex: str,
        *,
        text: str | None,
        entity_id: int,
        tax_account_id: int | None,
        label: str,
        client_ids: Sequence[int],
    ) -> bool:
        """Set whose `script_hex` is; True if it was new to the user DB (and is now being scanned)."""
        with db_errors():
            if text is not None:
                text = self._address_text(script_hex, text)
            new = tags.tag_address(
                self._writer,
                script_hex,
                text=text,
                entity_id=entity_id,
                tax_account_id=tax_account_id,
                label=label,
                client_ids=client_ids,
                at=self._now(),
            )
        if new:
            self._imports.request_sync()
        return new

    def accept_cospend(  # noqa: PLR0913 - the transaction, the address and the user's choice
        self,
        graph: Graph,
        txid: str,
        blockhash: str | None,
        script_hex: str,
        *,
        entity_id: int,
        tax_account_id: int | None,
        label: str,
    ) -> bool:
        """Accept a co-spend suggestion (`doxx.cospend`, T-504): `script_hex`, spent in `txid` alongside
        a recorded input of `entity_id`, becomes that owner's; the user's own goes into
        `tax_account_id`, one of the accounts it was co-spent with, and anyone else's into none.

        The transaction is read again here and the suggestion computed afresh, so only one the
        heuristic makes now can be accepted, never one a caller names; the write then checks, in its
        own transaction, that what it rested on still holds (`storage.tags.SuggestionGuard`). So a
        tag logged as an accepted `suggestion` is always one the heuristic made. Returns True, as the
        address is new."""
        found, candidate, guard = _suggested(graph, txid, blockhash, script_hex, entity_id)
        if candidate.tax_account_ids and tax_account_id not in candidate.tax_account_ids:
            raise ImportRefused("that account isn't one this address was co-spent with")
        if not candidate.tax_account_ids and tax_account_id is not None:
            raise ImportRefused("only your own address goes into a tax account")
        with db_errors():
            text = None if found.address is None else self._address_text(script_hex, found.address)
            new = tags.tag_address(
                self._writer,
                script_hex,
                text=text,
                entity_id=entity_id,
                tax_account_id=tax_account_id,
                label=label,
                client_ids=(),
                at=self._now(),
                origin="suggestion",
                guard=guard,
            )
        if new:
            self._imports.request_sync()
        return new

    def reject_cospend(
        self, graph: Graph, txid: str, blockhash: str | None, script_hex: str, entity_id: int
    ) -> int:
        """Reject a co-spend suggestion's owner (ADR 0047): remember that `script_hex` is not
        `entity_id`'s, wherever it is co-spent; its id. As for accepting, the suggestion is computed
        afresh, so only an owner the heuristic suggests now can be rejected (counted before rejected
        owners are left out), and the write checks that what it rested on still holds. A user account
        counts as the user: a rejection names an owner, never an account."""
        _, _, guard = _suggested(graph, txid, blockhash, script_hex, entity_id)
        with db_errors():
            return tags.reject_cospend(self._writer, script_hex, entity_id, guard=guard, at=self._now())

    def withdraw_rejection(self, rejection_id: int) -> None:
        """Undo a rejection that still holds (ADR 0047)."""
        with db_errors():
            tags.withdraw_rejection(self._writer, rejection_id, at=self._now())

    def set_override(self, txid: str, vout: int, entity_id: int, *, present: bool) -> int:
        """The user's answer whether `entity_id` can link coin `txid:vout` (ADR 0010: manual overrides
        persist): its id."""
        with db_errors():
            return overrides.set_override(
                self._writer, txid, vout, entity_id, present=present, at=self._now()
            )

    def withdraw_override(self, override_id: int) -> None:
        """Undo an override that still holds: the rules alone decide that coin's link again."""
        with db_errors():
            overrides.withdraw_override(self._writer, override_id, at=self._now())

    def rejections(self, after_id: int) -> tuple[list[tags.Rejection], int | None]:
        """Every holding rejection with an id above `after_id`, a page of at most `REJECTIONS_PAGE`, and
        the id to read the next page after (None on the last page; T-205). It needs no transaction, so a
        rejection whose source a reorg removed stays reachable (ADR 0047)."""
        with db_errors():
            reader = self._open_reader()
            try:
                rows = tags.rejections_page(reader, after_id, REJECTIONS_PAGE)
            finally:
                reader.close()
        page = rows[:REJECTIONS_PAGE]
        return page, (page[-1].id if len(rows) > REJECTIONS_PAGE else None)

    def _address_text(self, script_hex: str, text: str) -> str:
        refuse_private(text)  # before parsing, so a key gets the key refusal (T-703)
        reader = self._open_reader()
        try:
            chain = recorded_chain(reader)
        finally:
            reader.close()
        if chain is None:
            raise ImportRefused("no chain is recorded yet: connect to the node once before tagging")
        try:
            address = parse_address(text, chain)
        except AddressError:
            raise ImportRefused("that isn't an address of this chain") from None
        if address.script_hex != script_hex:
            raise ImportRefused("that address doesn't pay to that script")
        return address.text

    def set_mixing(self, txid: str, mixing: bool) -> None:
        with db_errors():
            tags.set_mixing(self._writer, txid, mixing, at=self._now())

    def changes(self, kind: str, subject: str) -> list[Change]:
        """One address's (`address_tag`, with its suggestion rejections, ADR 0047) or transaction's
        (`tx_flag`) change log, oldest first."""
        with db_errors():
            reader = self._open_reader()
            try:
                if kind == "address_tag":
                    return tags.address_history(reader, subject)
                return tags.changes(reader, (kind, subject))
            finally:
                reader.close()
