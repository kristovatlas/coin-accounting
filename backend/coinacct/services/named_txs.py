"""Caching the transactions the stored events and lot links name (PLAN §7, M6; ADR 0041 §1, §2;
THREAT_MODEL T-201, T-205, T-207, T-506, T-508; #372).

The ledger traces a wallet spend, and checks a link, against the transaction it names in the chain
cache (`services.ledger`). The graph view caches the transactions the user opens; this step, the last
of every chain sync (`services.chain_sync.sync`), caches the rest of what the ledger needs:

- **What:** the txid of every stored leaving event of a self-custody account, and of every lot link
  (`storage.tracing`), read in one snapshot. A txid is skipped once the cache holds a copy the
  ledger can use (`Tx.whole`, as `services.ledger` reads it), or a coinbase, which never is whole and
  which the ledger blocks as a link anyway (`bad_link`): asking again could add nothing. A copy
  missing spent outputs (one an older graph view cached as Core sent it) is asked for again, and
  the filled-in copy completes its row (`storage.chain_cache.put_tx`).
- **How:** through `chain/txs`, as the graph view fetches (F2 only, architecture §5): by `txindex`,
  without a block hash, with the inputs' spent outputs filled in where Core left them out
  (`fill_prevouts`), so the copy is whole. Only a confirmed transaction in the active chain is cached;
  one in the mempool never is (T-207), and is asked again at the next sync.
- **Tips:** the node's tip is read before the first fetch and after each one, and a transaction is
  cached only if the tip held still through its fetch, at the cache's reference tip; its block's
  height is that tip's height less its confirmations, plus one. A tip that moved stops the step, with
  nothing cached for that transaction: the next sync catches up first (T-207).
- **Bound:** at most `MAX_FETCHES` transactions are asked for per sync (T-205), so a long history
  can't hold the one job worker (architecture §3) and Core's scan slot behind it. Each is one
  `getrawtransaction` and one tip read, about four node calls. The rest wait: `NamedTxs.more` asks
  the tip poller for another sync at its next poll, if this one cached something. The list is
  rotated by the tip's height, so txids the node keeps refusing can't hold the same places forever.
- **Errors:** a txid the node doesn't have, or has only in a block outside its active chain, is
  skipped (`not_found`), and so is one whose reply couldn't be read or is over a budget (`refused`):
  the ledger then blocks the event as `no_transaction`, or the link as `bad_link`. A node that fails,
  is syncing or garbles its tip, a cancel, or a user DB that is busy or refuses a read or write (a
  `DbError`) stops the step. Every one is logged by its class name only, never the node's text,
  which can name the user's transactions (T-201, T-403). The step never fails the sync: confirmed
  progress is kept, and the next sync goes on.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final

from coinacct.chain import reorg, txs
from coinacct.chain.txs import ChainRpc, NodeError
from coinacct.domain.chain import Tx, is_hash
from coinacct.storage import accounts, chain_cache, events, tracing
from coinacct.storage.chain_state import Tip
from coinacct.storage.db import Connection, DbError, hold

log = logging.getLogger(__name__)

# Transactions asked for per sync (T-205): about four node calls each, a few seconds on a local node.
MAX_FETCHES: Final = 100


@dataclass(frozen=True, slots=True)
class NamedTxs:
    """What one caching step did: transactions `cached`, txids the node doesn't have in its active
    chain (`not_found`), those whose reply was refused (`refused`, malformed or over a budget), and
    those still in the mempool (`unconfirmed`). `left` named txids weren't asked for: the bound, a
    cancel, or the step stopping (`stopped`) left them for the next sync."""

    cached: int = 0
    not_found: int = 0
    refused: int = 0
    unconfirmed: int = 0
    left: int = 0
    stopped: bool = False

    @property
    def more(self) -> bool:
        """Whether another sync soon would get on: txids are left, and this step made progress."""
        return self.left > 0 and self.cached > 0 and not self.stopped


def _never() -> bool:
    return False


def named_txids(conn: Connection) -> list[str]:
    """The txids the ledger looks up that the chain cache has no usable copy of (`_settled`), sorted,
    in one snapshot (a deferred transaction on the writer, under its lock, architecture §3): every
    leaving event's of a self-custody account, and every lot link's."""
    with hold(conn):
        conn.execute("BEGIN")
        try:
            stored = events.events(conn)
            self_custody = {a.id for a in accounts.tax_accounts(conn) if a.kind == "self_custody"}
            named = {
                s.event.txid
                for s in stored
                if s.event.account in self_custody
                and s.event.kind not in events.ACQUISITIONS
                and s.event.txid is not None
            }
            named |= {h.link.txid for held in tracing.all_links(conn, stored).values() for h in held}
            return sorted(t for t in named if is_hash(t) and not _settled(chain_cache.cached_txs(conn, t)))
        finally:
            conn.execute("COMMIT")


def _settled(copies: Sequence[Tx]) -> bool:
    """Whether fetching the transaction again could add nothing: it is cached, and every copy is
    whole (`Tx.whole`, the ledger's test) or a coinbase, which never is (two copies are only ever
    BIP30's duplicate coinbases)."""
    return bool(copies) and all(c.whole or c.coinbase for c in copies)


def cache_named(
    rpc: ChainRpc, conn: Connection, cancelled: Callable[[], bool] = _never, *, limit: int = MAX_FETCHES
) -> NamedTxs:
    """Cache the confirmed transactions the stored events and links name that the cache lacks, at most
    `limit` of them, checking `cancelled` before each (§3 step 2). Never raises for the node or the
    user DB's `DbError`: see the module docstring."""
    try:
        wanted = named_txids(conn)
    except (DbError, events.EventError, tracing.TracingError) as e:
        # A damaged row's remedy is the ledger's to show (T-408); a busy DB waits for the next sync.
        log.warning("couldn't read the transactions events name (%s); none cached", type(e).__name__)
        return NamedTxs(stopped=True)
    if not wanted:
        return NamedTxs()
    tip = chain_cache.reference_tip(conn)
    start = 0 if tip is None else tip.height % len(wanted)
    order = wanted[start:] + wanted[:start]
    counts: Counter[str] = Counter()
    asked = 0
    stopped = False
    try:
        before = reorg.node_tip(rpc)
        for txid in order[:limit]:
            if cancelled():
                stopped = True
                break
            outcome, after = _one(rpc, conn, txid, before)
            asked += 1
            if outcome == "moved":
                stopped = True
                break
            counts[outcome] += 1
            before = after
    except (NodeError, reorg.NodeSyncingError, reorg.MalformedHeaderError, reorg.TipMovedError) as e:
        log.warning("caching the transactions events name stopped (%s)", type(e).__name__)
        stopped = True
    except DbError as e:  # busy, or a cached row that can't change: the next sync goes on
        log.warning("caching the transactions events name stopped on the user DB (%s)", type(e).__name__)
        stopped = True
    return NamedTxs(
        counts["cached"],
        counts["not_found"],
        counts["refused"],
        counts["unconfirmed"],
        len(order) - asked,
        stopped,
    )


def _one(  # noqa: PLR0911 - one outcome per way a fetch can end
    rpc: ChainRpc, conn: Connection, txid: str, before: Tip
) -> tuple[str, Tip]:
    """Fetch and cache one transaction: its outcome, and the node's tip after it. "moved": the tip
    moved during the fetch, or isn't the cache's reference tip, so nothing is cached (T-207)."""
    try:
        tx = txs.fetch_tx(rpc, txid)
        if tx.confirmed:
            tx = txs.fill_prevouts(rpc, tx)
    except (txs.TxNotFoundError, txs.StaleBlockError):
        return "not_found", reorg.node_tip(rpc)
    except (txs.MalformedTxError, txs.BudgetExceededError) as e:
        log.warning("a transaction an event names was refused (%s); not cached", type(e).__name__)
        return "refused", reorg.node_tip(rpc)
    after = reorg.node_tip(rpc)
    if after != before:
        return "moved", after
    if tx.blockhash is None:  # the mempool is never cached (T-207)
        return "unconfirmed", after
    if not tx.confirmed:  # `txindex` named a block that has left the active chain
        return "not_found", after
    height = after.height - tx.confirmations + 1
    if height < 0:
        log.warning("a transaction an event names has more confirmations than the tip allows; not cached")
        return "refused", after
    try:
        chain_cache.put_tx(conn, tx, height, after)
    except chain_cache.StaleTipError:
        return "moved", after  # the node's tip isn't the cache's yet: the next sync catches up first
    return "cached", after
