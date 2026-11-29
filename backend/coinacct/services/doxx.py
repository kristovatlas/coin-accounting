"""The doxx sets of the user's unspent coins, for the sell planner (PLAN §5, M4; ADR 0010; THREAT_MODEL
T-504, T-505, T-511).

`Planner.plan` reads the doxx engine's input from one snapshot of the user DB and its chain cache, runs
the engine (`doxx.engine`) and lists the user's unspent outputs (`history.own_utxos`) by doxx set:

- **The graph** is every transaction in the settled activity of the user's own scripts (as of the last
  finished sync, as the history views count it). A transaction the cache holds whole (the graph view
  caches what it expands) gives every input and output, each with the owner the user DB records for its
  script, so paid-to and receipt suggestions see third parties' coins. One it doesn't hold gives only
  the user's own receives and spends; its other coins are unknown (no owner), so a payment through it to
  an identity-knowing party can't be seen. Those transactions are listed in `uncached`, so the UI can say
  which links may be missing (T-511).
- **Entities** are named by their id; `identity` is every entity with `knows_identity`.
- **Mixing** is the user's flag on a transaction (`storage.tags.mixing`).
- **Received from K** comes from a recorded `withdrawal` with a txid, out of a custodial account whose
  custodian is K: each settled output of that transaction paying the account it went to. A withdrawal
  whose transaction pays none of that account's settled outputs is listed in `unmatched`. Other events
  name no payer, so nothing else is a receipt yet.
- **Overrides:** none are stored yet (PLAN §2's `doxx_tag.manual_override`), so the engine gets none.

A group's doxx set is the entities with a link to the coin, certain or inferred; each link keeps the
engine's provenance. An empty set means no known link, never "private" (T-505). Basis and holding period
need per-coin lots (M6's coin tracing, #293), so the plan doesn't have them yet.

The engine refusing the graph means the cache contradicts itself: a fixed refusal, which the API shows
as a 422 with no chain data in it (T-403).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from coinacct.domain.chain import Outpoint
from coinacct.doxx import engine
from coinacct.services.history import Utxo, own_utxos, settled_activity
from coinacct.services.imports import ImportRefused, db_errors
from coinacct.storage import accounts, chain_cache, events, tags
from coinacct.storage.accounts import ME
from coinacct.storage.chain_cache import reference_tip, scan_target
from coinacct.storage.chain_state import Tip, last_tip
from coinacct.storage.db import Connection

NOT_YET = ("basis", "holding_period")  # per-coin lots come with M6's coin tracing (#293)


@dataclass(frozen=True, slots=True)
class Link:
    """The engine's tag: the coin is doxxed to `entity_id`, by `reason`, from `txid` and coin `source`."""

    entity_id: int
    confidence: engine.Confidence
    reason: engine.Reason
    txid: str | None
    source: Outpoint | None
    heuristic: bool  # rests on the common-input cluster (T-504)


@dataclass(frozen=True, slots=True)
class Coin:
    utxo: Utxo
    links: tuple[Link, ...]


@dataclass(frozen=True, slots=True)
class Group:
    entity_ids: tuple[int, ...]  # the doxx set; empty: no known link
    sats: int
    coins: tuple[Coin, ...]


@dataclass(frozen=True, slots=True)
class Suggestion:
    """`txid` spends a coin of `entity_id`'s and pays the user's `outpoint`; no event records it (T-511)."""

    outpoint: Outpoint
    entity_id: int
    txid: str


@dataclass(frozen=True, slots=True)
class Unresolved:
    """A recorded receipt the engine couldn't apply: `not_identity` when its entity can't link coins."""

    outpoint: Outpoint
    entity_id: int
    why: str


@dataclass(frozen=True, slots=True)
class Plan:
    as_of: Tip | None
    catching_up: bool
    entities: dict[int, str]  # every entity a group, link or suggestion names
    groups: tuple[Group, ...]
    suggestions: tuple[Suggestion, ...]
    unresolved: tuple[Unresolved, ...]
    uncached: tuple[str, ...]  # graph transactions the cache doesn't hold whole
    unmatched: tuple[int, ...]  # withdrawal events whose transaction pays none of the account's outputs


def _text(o: Outpoint) -> str:
    return f"{o.txid}:{o.vout}"


def _outpoint(text: str) -> Outpoint:
    txid, _, vout = text.rpartition(":")
    return Outpoint(txid, int(vout))


@dataclass(frozen=True, slots=True)
class _Graph:
    txs: tuple[engine.Tx, ...]
    owned: dict[str, int | None]  # the user's outpoints in the graph, with their script's tax account
    uncached: tuple[str, ...]


type _Activity = tuple[dict[str, tuple[int, str]], dict[str, str], dict[str, dict[int, str]]]


def _activity(conn: Connection, own: list[str]) -> _Activity:
    """The settled activity of the user's scripts: each transaction's block, each coin's script, and
    each transaction's spends of the user's coins."""
    scripts: dict[str, str] = {}  # outpoint -> script, where known
    found: dict[str, tuple[int, str]] = {}  # txid -> (height, block): the later of two BIP30 copies
    spends: dict[str, dict[int, str]] = {}  # txid -> input index -> the user's outpoint it spends
    for script in own:
        for e in settled_activity(conn, script):
            if e.txid not in found or e.height > found[e.txid][0]:
                found[e.txid] = (e.height, e.blockhash)
            if e.kind == "receive":
                scripts[f"{e.txid}:{e.n}"] = script
            elif e.prevout is not None:
                scripts[_text(e.prevout)] = script
                spends.setdefault(e.txid, {})[e.n] = _text(e.prevout)
    return found, scripts, spends


def _graph(conn: Connection) -> _Graph:
    owners = {a.script_hex: a for a in accounts.addresses(conn)}
    found, scripts, spends = _activity(conn, [s for s, a in owners.items() if a.entity_id == ME])
    cached = {t: chain_cache.get_tx(conn, t, found[t][1]) for t in sorted(found)}
    width: dict[str, int] = {}
    for t, tx in cached.items():
        if tx is not None:
            for n, out in enumerate(tx.outputs):
                scripts.setdefault(f"{t}:{n}", out.script_hex)
            for i in tx.inputs:
                if i.prevout is not None and i.spent is not None:
                    scripts.setdefault(_text(i.prevout), i.spent.script_hex)
            width[t] = len(tx.outputs)
    referenced = {_outpoint(o) for o in scripts}
    referenced |= {i.prevout for tx in cached.values() if tx for i in tx.inputs if i.prevout}
    for o in referenced:  # an uncached transaction lists its outputs up to the highest one named
        if o.txid in cached and cached[o.txid] is None:
            width[o.txid] = max(width.get(o.txid, 0), o.vout + 1)

    def coin(outpoint: str) -> engine.Coin:
        script = scripts.get(outpoint)
        if script is None:  # a coin of someone's the cache doesn't show: one key per unknown coin
            return engine.Coin(outpoint, "?" + outpoint, owned=False)
        owner = owners.get(script)
        if owner is not None and owner.entity_id == ME:
            return engine.Coin(outpoint, script, owned=True)
        return engine.Coin(
            outpoint, script, owned=False, entity=None if owner is None else str(owner.entity_id)
        )

    graph: list[engine.Tx] = []
    for t, tx in cached.items():
        if tx is not None:
            inputs = tuple(coin(_text(i.prevout)) for i in tx.inputs if i.prevout is not None)
        else:
            inputs = tuple(coin(o) for _, o in sorted(spends.get(t, {}).items()))
        outputs = tuple(coin(f"{t}:{n}") for n in range(width.get(t, 0)))
        graph.append(engine.Tx(t, inputs, outputs, mixing=tags.mixing(conn, t) is True))
    owned = {c.outpoint: owners[c.address].tax_account_id for tx in graph for c in tx.outputs if c.owned}
    return _Graph(tuple(graph), owned, tuple(t for t, tx in cached.items() if tx is None))


def _received(conn: Connection, graph: _Graph) -> tuple[list[engine.Received], list[int]]:
    """Each recorded withdrawal from a custodian's account, as the outputs it paid the destination."""
    try:
        stored = events.events(conn)
    except events.EventError as err:  # its fixed message names the remedy (T-408)
        raise ImportRefused(str(err)) from None
    custodian = {a.id: a.entity_id for a in accounts.tax_accounts(conn)}
    received: list[engine.Received] = []
    unmatched: list[int] = []
    for s in stored:
        e = s.event
        k = custodian.get(e.account)
        if e.kind != "withdrawal" or e.txid is None or k is None:
            continue
        paid = [
            o for o, account in sorted(graph.owned.items()) if o.startswith(f"{e.txid}:") and account == e.to
        ]
        if not paid:
            unmatched.append(s.id)
        received += [engine.Received(o, str(k)) for o in paid]
    return received, unmatched


def _read(conn: Connection) -> Plan:
    as_of = last_tip(conn)
    graph = _graph(conn)
    received, unmatched = _received(conn, graph)
    names = {e.id: e.name for e in accounts.entities(conn)}
    identity = frozenset(str(e.id) for e in accounts.entities(conn) if e.knows_identity)
    try:
        result = engine.doxx(graph.txs, identity, received)
    except engine.DoxxError:
        raise ImportRefused("the cached chain data doesn't form one history; sync again") from None
    links: dict[str, list[Link]] = {}
    for t in result.tags:
        source = None if t.source is None else _outpoint(t.source)
        link = Link(int(t.entity), t.confidence, t.reason, t.txid, source, t.heuristic)
        links.setdefault(t.outpoint, []).append(link)
    grouped: dict[tuple[int, ...], list[Coin]] = {}
    for u in own_utxos(conn):
        mine = tuple(links.get(f"{u.txid}:{u.vout}", ()))
        grouped.setdefault(tuple(sorted({link.entity_id for link in mine})), []).append(Coin(u, mine))
    groups = tuple(
        Group(k, sum(c.utxo.sats for c in coins), tuple(coins)) for k, coins in sorted(grouped.items())
    )
    suggestions = tuple(Suggestion(_outpoint(s.outpoint), int(s.entity), s.txid) for s in result.suggested)
    unresolved = tuple(Unresolved(_outpoint(u.outpoint), int(u.entity), u.why) for u in result.unresolved)
    named = {k for g in groups for k in g.entity_ids} | {s.entity_id for s in suggestions}
    named |= {u.entity_id for u in unresolved}
    return Plan(
        as_of,
        scan_target(conn) is not None and reference_tip(conn) != as_of,
        {k: names[k] for k in sorted(named)},
        groups,
        suggestions,
        unresolved,
        graph.uncached,
        tuple(unmatched),
    )


class Planner:
    """What the API's sell-planner route calls; reads only, from the user DB and its chain cache."""

    def __init__(self, open_reader: Callable[[], Connection]) -> None:
        self._open_reader = open_reader

    def plan(self) -> Plan:
        with db_errors():
            reader = self._open_reader()
            try:
                reader.execute("BEGIN")  # one snapshot of tags, events, owners and the cache
                try:
                    return _read(reader)
                finally:
                    if reader.in_transaction:
                        reader.execute("COMMIT")
            finally:
                reader.close()
