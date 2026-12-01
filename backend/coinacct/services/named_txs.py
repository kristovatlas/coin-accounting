"""Caching the transactions the stored events and lot links name (PLAN §7, M6; ADR 0041 §1, §2;
THREAT_MODEL T-201, T-205, T-207, T-506, T-508; #372, #378).

The ledger traces a wallet spend, and checks a link, against the transaction it names in the chain
cache (`services.ledger`). The graph view caches the transactions the user opens; this step, the last
of every chain sync (`services.chain_sync.sync`), caches the rest of what the ledger needs:

- **What:** the txid of every stored leaving event of a self-custody account, of every lot link
  (`storage.tracing`), and of every transaction the sync's scans recorded paying a self-custody
  account's script (`storage.chain_cache.activity_for`: the coins it received, which the ledger passes
  to the engine as `Received`, ADR 0041 §4), read in one snapshot. A txid is skipped once the cache
  holds a copy the ledger can use (`Tx.whole`, as `services.ledger` reads it), or a coinbase, which
  never is whole (the ledger takes one as it is, received or linked: `services.ledger._linked`),
  and every copy's position in its block is
  known: asking again could add nothing.
- **Positions (ADR 0046 §5):** the ledger orders chain events by height, then position in the block.
  Once a named transaction is cached, each copy whose position isn't known yet gets it from its
  block's txid list (`txs.block_txids`, one `getblock` per distinct block in a step; the step keeps
  only the positions of its own batch's txids, T-205), stored against the cache's reference tip
  (`storage.chain_cache.put_position`).
  A block that left the active chain is skipped (`not_found`); a list without the transaction, or a
  position the cache refuses, is `refused`. A copy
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
- **Bound:** one budget for the whole step (T-205), so a long history can't hold the one job worker
  (architecture §3) and Core's scan slot behind it: at most `MAX_FETCHES` transactions, and at most
  `MAX_CALLS` node calls, counted as `chain/` makes them. Each transaction costs one
  `getrawtransaction` and a three-call tip read, plus one call per distinct parent when its spent
  outputs must be filled in (`fill_prevouts`). Those parents are counted before any is fetched: one
  that can't fit in what's left of the budget ends the step there, for the next sync, and one that
  couldn't fit even in a whole step is refused (the graph view, with its own budget, can still cache
  it). So a step makes at most `MAX_CALLS` node calls, and `cancelled` is checked before each
  transaction; the parents of one transaction are fetched without a check between them. The rest
  wait: `NamedTxs.more` asks the tip poller for another sync at its next poll, if this one cached
  something. The list is rotated by a whole batch per tip height, so txids the node keeps refusing
  can't hold the same places, and successive tips ask for different windows.
- **Errors:** a txid the node doesn't have, or has only in a block outside its active chain, is
  skipped (`not_found`), and so is one whose reply couldn't be read or is over a budget, or that the
  user DB refuses to cache (a cached copy that can't change, a height it won't take): `refused`.
  The ledger then blocks the event, or the arrival its link names, as `no_transaction`, unless what is
  known already shows the link wrong (`bad_link`, #527; or `identical_outputs`), across events too
  (#534). A node that fails, is syncing or garbles its tip, a cancel, a busy user DB, or one that refuses
  a read (a `DbError`, or a raw SQLite error, logged by its SQLite code name) stops the step. Every one is
  logged by its class name only, never the node's or SQLite's text, which can name the user's
  transactions (T-201, T-403). The step never fails the sync: confirmed progress is kept, and the next
  sync goes on.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from coinacct.chain import reorg, txs
from coinacct.chain.txs import ChainRpc, NodeError
from coinacct.domain.chain import Tx, is_hash
from coinacct.storage import accounts, chain_cache, events, tracing
from coinacct.storage.chain_state import Tip
from coinacct.storage.db import Connection, DbBusy, DbError, SqliteError, hold

log = logging.getLogger(__name__)

# Transactions asked for per sync (T-205): four node calls each when Core sends the spent outputs.
MAX_FETCHES: Final = 100
# Node calls per sync (T-205), spent-output fetches included: a few seconds on a local node.
MAX_CALLS: Final = 1_000
# What `chain/` spends on each (T-205): `reorg.node_tip` makes three calls; `txs.fetch_tx` without a
# block hash makes one, `txs.fill_prevouts` one per distinct parent, and `txs.block_txids` one.
TIP_CALLS: Final = 3
FETCH_CALLS: Final = 1
BLOCK_CALLS: Final = 1


@dataclass(frozen=True, slots=True)
class NamedTxs:
    """What one caching step did: transactions `cached`, txids the node doesn't have in its active
    chain (`not_found`), those whose reply was refused (`refused`, malformed, over a budget, or
    refused by the user DB), and those still in the mempool (`unconfirmed`). `left` named txids
    weren't asked for: the bounds, a cancel, or the step stopping (`stopped`) left them for the next
    sync."""

    cached: int = 0
    not_found: int = 0
    refused: int = 0
    unconfirmed: int = 0
    left: int = 0
    stopped: bool = False
    positioned: int = 0  # cached already, and only its position in the block was asked for

    @property
    def more(self) -> bool:
        """Whether another sync soon would get on: txids are left, and this step made progress."""
        return self.left > 0 and (self.cached + self.positioned) > 0 and not self.stopped


class _Calls:
    """The node calls a step has left (`MAX_CALLS`, T-205), counted as `chain/` makes them."""

    def __init__(self, budget: int, batch: Collection[str] = ()) -> None:
        self.budget = budget
        self.left = budget
        self.batch = frozenset(batch)  # the txids this step may ask about
        # each block asked this step: the positions of the batch's txids it lists, and no others, so a
        # step holds at most one position per txid however long the blocks' lists are (T-205)
        self.blocks: dict[str, dict[str, int]] = {}

    def spend(self, n: int) -> None:
        self.left -= n


def _never() -> bool:
    return False


def named_txids(conn: Connection) -> list[str]:
    """The txids the ledger looks up that the chain cache has no usable copy of (`_settled`), sorted,
    in one snapshot (a deferred transaction on the writer, under its lock, architecture §3): every
    leaving event's of a self-custody account, every lot link's, and every transaction the chain sync
    saw paying or spending from the script of a self-custody account with a tracking start, or whose
    method tracing doesn't support (the coins it received, ADR 0041 §3-4, and the transactions that
    spent its coins, §2; the ledger passes no others')."""
    with hold(conn):
        conn.execute("BEGIN")
        try:
            stored = events.events(conn)
            tax_accounts = [a for a in accounts.tax_accounts(conn) if a.kind == "self_custody"]
            self_custody = {a.id for a in tax_accounts}
            named = {
                s.event.txid
                for s in stored
                if s.event.account in self_custody
                and s.event.kind not in events.ACQUISITIONS
                and s.event.txid is not None
            }
            named |= {h.link.txid for held in tracing.all_links(conn, stored).values() for h in held}
            # the ledger passes no others': a traced wallet's, and one whose method tracing doesn't
            # support, whose coins from outside block it (ADR 0041 §3), with or without a start
            started = set(tracing.tracking_starts(conn)) & self_custody
            started |= {a.id for a in tax_accounts if a.standing_method == "specific"}
            # each transaction paying a traced wallet's script (a coin received, ADR 0041 §4), or spending
            # one of its coins (a transaction no stored event may name, §2)
            named |= {
                a.txid
                for address in accounts.addresses(conn)
                if address.tax_account_id in started
                for a in chain_cache.activity_for(conn, address.script_hex)
            }
            return sorted(t for t in named if is_hash(t) and not _settled(conn, t))
        finally:
            if conn.in_transaction:  # SQLite may have rolled back already: keep the first error
                conn.execute("COMMIT")


def _whole(copies: Sequence[Tx]) -> bool:
    """Whether fetching the transaction again could add nothing to its rows: it is cached, and every
    copy is whole (`Tx.whole`, the ledger's test) or a coinbase, which never is (two copies are only
    ever BIP30's duplicate coinbases)."""
    return bool(copies) and all(c.whole or c.coinbase for c in copies)


def _settled(conn: Connection, txid: str) -> bool:
    """Whether the step could add nothing for `txid`: its copies are whole, and each one's position in
    its block is known (ADR 0046 §5). A damaged stored position (T-408) leaves it unsettled, and `_place`
    refuses that txid alone, with no node call, so one damaged row never stops the step for the others."""
    copies = chain_cache.cached_txs(conn, txid)
    return _whole(copies) and all(isinstance(_stored(conn, c), int) for c in copies)


def _stored(conn: Connection, copy: Tx) -> int | Literal["damaged"] | None:
    """A cached copy's stored position: None if it isn't known yet, "damaged" if the cache refuses it
    (T-408). A busy DB isn't damage: it is raised, and the step stops for the next sync."""
    if copy.blockhash is None:
        return None
    try:
        return chain_cache.position(conn, copy.txid, copy.blockhash, coinbase=copy.coinbase)
    except DbBusy:
        raise
    except DbError:
        return "damaged"


def _sqlite_name(e: SqliteError) -> str:
    """SQLite's error code name, or the class: never the message, which can quote a row (T-201)."""
    name = getattr(e, "sqlite_errorname", "")
    return name if isinstance(name, str) and name.startswith("SQLITE_") else type(e).__name__


def cache_named(
    rpc: ChainRpc,
    conn: Connection,
    cancelled: Callable[[], bool] = _never,
    *,
    limit: int = MAX_FETCHES,
    calls: int = MAX_CALLS,
) -> NamedTxs:
    """Cache the confirmed transactions the stored events and links name that the cache lacks, at most
    `limit` of them in at most `calls` node calls, checking `cancelled` before each transaction (§3
    step 2). Never raises for the node or the user DB: see the module docstring."""
    try:
        wanted = named_txids(conn)
        tip = chain_cache.reference_tip(conn) if wanted else None
    except (DbError, events.EventError, tracing.TracingError) as e:
        # A damaged event or link's remedy is the ledger's to show (T-408); a damaged stored position
        # stops only its own txid (`_settled`, `_place`); a busy DB waits for the next sync.
        log.warning("couldn't read the transactions events name (%s); none cached", type(e).__name__)
        return NamedTxs(stopped=True)
    except SqliteError as e:
        log.warning("couldn't read the transactions events name (%s); none cached", _sqlite_name(e))
        return NamedTxs(stopped=True)
    if not wanted:
        return NamedTxs()
    # Each tip starts a whole batch further on, so successive tips ask for different windows (T-205).
    start = 0 if tip is None else (tip.height * limit) % len(wanted)
    order = wanted[start:] + wanted[:start]
    counts: Counter[str] = Counter()
    budget = _Calls(calls, order[:limit])
    asked = 0
    stopped = False
    try:
        budget.spend(TIP_CALLS)
        before = reorg.node_tip(rpc)
        for txid in order[:limit]:
            if cancelled():
                stopped = True
                break
            if budget.left < FETCH_CALLS + TIP_CALLS + BLOCK_CALLS:
                break  # the bound: the rest wait
            outcome, after = _one(rpc, conn, txid, before, budget)
            if outcome == "budget":
                break  # its spent outputs don't fit in what's left: the next sync asks first
            asked += 1
            if outcome == "moved":
                stopped = True
                break
            counts[outcome] += 1
            before = after
    except (NodeError, reorg.NodeSyncingError, reorg.MalformedHeaderError, reorg.TipMovedError) as e:
        log.warning("caching the transactions events name stopped (%s)", type(e).__name__)
        stopped = True
    except DbError as e:  # busy: the next sync goes on
        log.warning("caching the transactions events name stopped on the user DB (%s)", type(e).__name__)
        stopped = True
    except SqliteError as e:
        log.warning("caching the transactions events name stopped on the user DB (%s)", _sqlite_name(e))
        stopped = True
    return NamedTxs(
        counts["cached"],
        counts["not_found"],
        counts["refused"],
        counts["unconfirmed"],
        len(order) - asked,
        stopped,
        counts["positioned"],
    )


def _parents(tx: Tx) -> int:
    """The distinct parents `txs.fill_prevouts` would fetch for `tx`: those of the inputs whose spent
    output Core left out."""
    return len({i.prevout.txid for i in tx.inputs if not i.coinbase and i.spent is None and i.prevout})


def _one(rpc: ChainRpc, conn: Connection, txid: str, before: Tip, budget: _Calls) -> tuple[str, Tip]:
    """Cache one transaction and its position in its block: its outcome, and the node's tip after it.
    "positioned": it was cached whole already, and only its position was asked for."""
    if _whole(chain_cache.cached_txs(conn, txid)):
        return _place(rpc, conn, txid, before, budget, done="positioned")
    outcome, after = _fetch(rpc, conn, txid, before, budget)
    if outcome != "cached":
        return outcome, after
    return _place(rpc, conn, txid, after, budget, done="cached")


def _place(  # noqa: PLR0911, PLR0913 - one outcome per way it can end; as `_one`, and its outcome
    rpc: ChainRpc, conn: Connection, txid: str, tip: Tip, budget: _Calls, *, done: str
) -> tuple[str, Tip]:
    """Record the position of each cached copy of `txid` whose position isn't known, from its block's
    txids (ADR 0046 §5): `done` once each is known. "budget": a block's txids don't fit in the node calls
    left. A block that left the active chain is "not_found"; a block not listing the transaction, or a
    position the cache refuses, "refused". The block's list depends only on its hash, and the cache
    checks `tip` is still its reference tip, so the node's tip isn't read again (T-207)."""
    blocks = budget.blocks
    for copy in chain_cache.cached_txs(conn, txid):
        blockhash = copy.blockhash
        stored = _stored(conn, copy)
        if stored == "damaged":
            log.warning("a stored position was refused; no position")
            return "refused", tip
        if blockhash is None or stored is not None:
            continue
        if blockhash not in blocks:
            if budget.left < BLOCK_CALLS:
                return "budget", tip
            budget.spend(BLOCK_CALLS)
            try:
                keep = budget.batch | {txid}
                blocks[blockhash] = {t: i for i, t in enumerate(txs.block_txids(rpc, blockhash)) if t in keep}
            except txs.StaleBlockError:
                return "not_found", tip
            except txs.MalformedTxError as e:
                log.warning("a block's transaction list was refused (%s); no position", type(e).__name__)
                return "refused", tip
        found = blocks[blockhash].get(txid)
        if found is None:
            log.warning("a cached transaction isn't in its block's list; no position")
            return "refused", tip
        try:
            chain_cache.put_position(conn, txid, blockhash, found, tip)
        except chain_cache.StaleTipError:
            return "moved", tip
        except DbBusy:
            raise
        except DbError as e:
            log.warning("a position was refused by the user DB (%s)", type(e).__name__)
            return "refused", tip
    return done, tip


def _fetch(  # noqa: PLR0911 - one outcome per way a fetch can end
    rpc: ChainRpc, conn: Connection, txid: str, before: Tip, budget: _Calls
) -> tuple[str, Tip]:
    """Fetch and cache one transaction: its outcome, and the node's tip after it. "moved": the tip
    moved during the fetch, or isn't the cache's reference tip, so nothing is cached (T-207).
    "budget": its spent outputs don't fit in the node calls left (T-205), so nothing more is asked."""
    try:
        budget.spend(FETCH_CALLS)
        tx = txs.fetch_tx(rpc, txid)
        if tx.confirmed and not tx.prevouts_known:
            parents = _parents(tx)
            if FETCH_CALLS + parents + TIP_CALLS + BLOCK_CALLS > budget.budget - TIP_CALLS:
                raise txs.BudgetExceededError("too many parents to look up in one sync")
            if parents + TIP_CALLS + BLOCK_CALLS > budget.left:
                return "budget", before
            budget.spend(parents)
            tx = txs.fill_prevouts(rpc, tx)
    except (txs.TxNotFoundError, txs.StaleBlockError):
        budget.spend(TIP_CALLS)
        return "not_found", reorg.node_tip(rpc)
    except (txs.MalformedTxError, txs.BudgetExceededError) as e:
        log.warning("a transaction an event names was refused (%s); not cached", type(e).__name__)
        budget.spend(TIP_CALLS)
        return "refused", reorg.node_tip(rpc)
    budget.spend(TIP_CALLS)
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
    except DbBusy:
        raise  # the whole step waits for the next sync
    except DbError as e:  # a cached copy that can't change, or a height it refuses: skip this one
        log.warning(
            "a transaction an event names was refused by the user DB (%s); not cached", type(e).__name__
        )
        return "refused", after
    return "cached", after
