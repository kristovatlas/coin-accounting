"""The doxx sets of the user's unspent coins, for the sell planner (PLAN §5, M4; ADR 0010; THREAT_MODEL
T-504, T-505, T-511).

`Planner.plan` reads the doxx engine's input from one snapshot of the user DB and its chain cache, runs
the engine (`doxx.engine`) and lists the user's unspent outputs (`history.own_utxos`) by doxx set:

- **The graph** is every transaction in the settled activity of the user's own scripts (as of the last
  finished sync, as the history views count it). A transaction the cache holds whole (the graph view
  caches what it expands) gives every input and output, each with the owner the user DB records for its
  script, so paid-to and receipt suggestions see third parties' coins. One it doesn't hold gives the
  user's own receives and spends, plus those of the addresses tagged to someone else (the chain jobs
  scan every address in the user DB), so a payment to a tagged address is seen; its other coins are
  unknown (no owner), so a payment through it to an untagged identity-knowing party can't be seen.
  Those transactions are listed in `uncached`, and a cached one missing an input's spent coin in
  `partial`, so the UI can say which links may be missing (T-511). No transaction touching none of the
  user's scripts is added.
- **Addresses:** the engine's key for a script is `s:` and its hex, never empty (an empty scriptPubKey
  is one script, and the engine refuses an empty key); an unknown coin's is `?` and its outpoint.
- **Coverage:** an owned script whose history isn't scanned through `as_of` is listed in `incomplete`
  (by script hex, as the history routes name addresses): links through its missing history may be
  missing from other coins too. `complete` is the whole plan's: a finished sync, no catch-up under way
  and no owned script left incomplete.
- **Entities** are named by their id; `identity` is every entity with `knows_identity`.
- **Mixing** is the user's flag on a transaction (`storage.tags.flags`); only a flag set to mixing
  counts. Auto-detection only suggests (ADR 0010: heuristics are never applied automatically): a cached
  transaction nobody flagged that looks like a CoinJoin is listed in `detected_mixes`, and the engine
  still treats it as not mixing, so its links keep their confidence until the user flags it (T-504,
  T-505). It looks like one when it pays three or more outputs of one value
  (`doxx.cospend.looks_like_coinjoin`) and spends at least two coins, one of them not the user's: a
  transaction spending only the user's coins (a split into equal coins, a batched payment) is no
  multi-party mix. An uncached transaction's coins aren't known, so none is listed.
- **Received from K** comes from a recorded `withdrawal` with a txid, out of a custodial account whose
  custodian is K into a self-custody account: each settled output of that transaction paying the
  account it went to. Once a sync has finished, a withdrawal whose transaction pays none of that
  account's settled outputs is listed in `unmatched`, unless the cache shows the transaction only above
  `as_of` (a catch-up's); one with no txid is listed in `withdrawals_without_txid`. A withdrawal into
  another custodial account can't pay the user's outputs, so it is neither. Other events name no
  payer, so nothing else is a receipt yet.
- **Overrides** are the user's (`storage.overrides`, PLAN §2's `doxx_tag.manual_override`): each holding
  one goes to the engine, which adds a certain `manual` link that propagates, or removes a link that
  no rule gives back (ADR 0010: manual overrides persist). The plan lists them (`overrides`), the links
  the removals kept off, on the coin named or downstream (`suppressed`, so no certain link is lost
  without a word, T-511), and each one the engine couldn't apply in `unresolved` (kind `override`: the
  coin isn't one of the user's in the graph, a reorg may have removed it).

A group's doxx set is the entities with a link to the coin, certain or inferred; each link keeps the
engine's provenance. The reply gives an empty set for a coin with no known link; the view must call it
that, never "private" (T-505). Basis and holding period need per-coin lots (M6's coin tracing, #293),
so the plan doesn't have them yet.

The engine refusing the graph means the cache contradicts itself: a fixed refusal, which the API shows
as a 422 with no chain data in it (T-403). So does the activity contradicting a cached transaction
(T-408).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from coinacct.domain.chain import Outpoint, Tx
from coinacct.doxx import engine
from coinacct.doxx.cospend import looks_like_mix
from coinacct.services.history import Utxo, own_utxos, scanned_to
from coinacct.services.imports import ImportRefused, db_errors
from coinacct.storage import accounts, chain_cache, events, overrides, tags
from coinacct.storage.accounts import ME
from coinacct.storage.chain_cache import Activity, reference_tip, scan_target
from coinacct.storage.chain_state import Tip, last_tip
from coinacct.storage.db import Connection

NOT_YET = ("basis", "holding_period")  # per-coin lots come with M6's coin tracing (#293)
DAMAGED = "the cached chain data is damaged (T-408); remove the user DB's cache and sync again"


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
    """A recorded receipt or an override the engine couldn't apply: `not_identity` when its entity can't
    link coins, `not_owned` when the coin isn't one of the user's in the graph."""

    outpoint: Outpoint
    entity_id: int
    why: str
    kind: str = "received"  # or "override"


@dataclass(frozen=True, slots=True)
class Suppressed:
    """A link the user's removals kept off `outpoint`, there or downstream (T-511)."""

    outpoint: Outpoint
    link: Link


@dataclass(frozen=True, slots=True)
class Plan:
    as_of: Tip | None
    catching_up: bool
    complete: bool  # a finished sync, no catch-up, and every owned script scanned through `as_of`
    entities: dict[int, str]  # every entity a group, link or suggestion names
    groups: tuple[Group, ...]
    suggestions: tuple[Suggestion, ...]
    unresolved: tuple[Unresolved, ...]
    uncached: tuple[str, ...]  # graph transactions the cache doesn't hold
    partial: tuple[str, ...]  # cached graph transactions missing an input's spent coin
    detected_mixes: tuple[str, ...]  # unflagged cached transactions that look like a CoinJoin: suggestions
    incomplete: tuple[str, ...]  # the owned scripts not scanned through `as_of`
    unmatched: tuple[int, ...]  # withdrawal events whose transaction pays none of the account's outputs
    withdrawals_without_txid: tuple[int, ...]  # withdrawal events naming no transaction
    overrides: tuple[overrides.Override, ...] = ()  # the user's, holding
    suppressed: tuple[Suppressed, ...] = ()


def _text(o: Outpoint) -> str:
    return f"{o.txid}:{o.vout}"


def _outpoint(text: str) -> Outpoint:
    txid, _, vout = text.rpartition(":")
    return Outpoint(txid, int(vout))


def _link(t: engine.Tag) -> Link:
    source = None if t.source is None else _outpoint(t.source)
    return Link(int(t.entity), t.confidence, t.reason, t.txid, source, t.heuristic)


def _key(script: str) -> str:
    """The engine's address for a known script: never empty, never an unknown coin's `?` key."""
    return "s:" + script


@dataclass(frozen=True, slots=True)
class _Graph:
    txs: tuple[engine.Tx, ...]
    owned: dict[str, int | None]  # the user's outpoints in the graph, with their script's tax account
    uncached: tuple[str, ...]
    partial: tuple[str, ...]
    detected: tuple[str, ...]  # cached transactions nobody flagged that look like a CoinJoin: suggestions


@dataclass(slots=True)
class _Activity:
    """The settled activity the graph is built from: each transaction's block, each coin's script, and
    each transaction's spends, by input index."""

    found: dict[str, tuple[int, str]]  # txid -> (height, block): the later of two BIP30 copies
    scripts: dict[str, str]  # outpoint -> script, where known
    spends: dict[str, dict[int, str]]  # txid -> input index -> the outpoint it spends


def _note[K, V](seen: dict[K, V], key: K, value: V) -> None:
    """Record `value` under `key`; a different value already there means damaged data (T-408)."""
    if seen.setdefault(key, value) != value:
        raise ImportRefused(DAMAGED)


def _settled(events: Iterable[Activity], as_of: Tip | None) -> list[Activity]:
    return [] if as_of is None else [e for e in events if e.height <= as_of.height]


def _record(into: _Activity, script: str, e: Activity) -> None:
    if e.kind == "receive":
        _note(into.scripts, f"{e.txid}:{e.n}", script)
    elif e.prevout is not None:
        _note(into.scripts, _text(e.prevout), script)
        _note(into.spends.setdefault(e.txid, {}), e.n, _text(e.prevout))


def _activity(
    own: dict[str, list[Activity]], tagged: dict[str, list[Activity]], as_of: Tip | None
) -> _Activity:
    """The user's settled activity, with the tagged addresses' activity in the same transactions (the
    same blocks); a tagged address's activity adds no transaction."""
    into = _Activity({}, {}, {})
    for script, activity in own.items():
        for e in _settled(activity, as_of):
            if e.txid not in into.found or e.height > into.found[e.txid][0]:
                into.found[e.txid] = (e.height, e.blockhash)
            _record(into, script, e)
    for script, activity in tagged.items():
        for e in _settled(activity, as_of):
            if e.txid in into.found and into.found[e.txid][1] == e.blockhash:
                _record(into, script, e)
    return into


def _check_cached(tx: Tx, scripts: dict[str, str], spends: dict[int, str]) -> bool:
    """Note a cached transaction's coins' scripts, refusing any the activity contradicts (T-408), and
    the activity's spends in it, which must be its inputs. True if a non-coinbase input's spent coin
    isn't cached (the transaction is partial)."""
    for n, out in enumerate(tx.outputs):
        _note(scripts, f"{tx.txid}:{n}", out.script_hex)
    partial = False
    for i in tx.inputs:
        if i.prevout is not None:
            if i.spent is None:
                partial = True
            else:
                _note(scripts, _text(i.prevout), i.spent.script_hex)
    for n, prevout in spends.items():
        spent = tx.inputs[n].prevout if n < len(tx.inputs) else None
        if spent is None or _text(spent) != prevout:
            raise ImportRefused(DAMAGED)
    return partial


def _graph(conn: Connection, owners: dict[str, accounts.Address], act: _Activity) -> _Graph:
    found, scripts, spends = act.found, act.scripts, act.spends
    cached = {t: chain_cache.get_tx(conn, t, found[t][1]) for t in sorted(found)}
    width: dict[str, int] = {}
    partial: list[str] = []
    for t, tx in cached.items():
        if tx is not None:
            if _check_cached(tx, scripts, spends.get(t, {})):
                partial.append(t)
            width[t] = len(tx.outputs)
    referenced = {_outpoint(o) for o in scripts}
    referenced |= {i.prevout for tx in cached.values() if tx for i in tx.inputs if i.prevout}
    for o in referenced:
        if o.txid in cached:
            if cached[o.txid] is None:  # an uncached transaction lists its outputs up to the highest named
                width[o.txid] = max(width.get(o.txid, 0), o.vout + 1)
            elif o.vout >= width[o.txid]:  # an output a cached transaction doesn't have
                raise ImportRefused(DAMAGED)

    def coin(outpoint: str) -> engine.Coin:
        script = scripts.get(outpoint)
        if script is None:  # a coin of someone's the cache doesn't show: one key per unknown coin
            return engine.Coin(outpoint, "?" + outpoint, owned=False)
        owner = owners.get(script)
        if owner is not None and owner.entity_id == ME:
            return engine.Coin(outpoint, _key(script), owned=True)
        entity = None if owner is None else str(owner.entity_id)
        return engine.Coin(outpoint, _key(script), owned=False, entity=entity)

    flags = tags.flags(conn)
    graph: list[engine.Tx] = []
    detected: list[str] = []
    for t, tx in cached.items():
        if tx is not None:
            inputs = tuple(coin(_text(i.prevout)) for i in tx.inputs if i.prevout is not None)
        else:
            inputs = tuple(coin(o) for _, o in sorted(spends.get(t, {}).items()))
        outputs = tuple(coin(f"{t}:{n}") for n in range(width.get(t, 0)))
        if (
            t not in flags
            and tx is not None
            and looks_like_mix([o.sats for o in tx.outputs], [c.owned for c in inputs])
        ):
            detected.append(t)  # a suggestion only: the engine still takes it as not mixing
        graph.append(engine.Tx(t, inputs, outputs, mixing=flags.get(t) is True))
    owned = {
        c.outpoint: owners[scripts[c.outpoint]].tax_account_id for tx in graph for c in tx.outputs if c.owned
    }
    uncached = tuple(t for t, tx in cached.items() if tx is None)
    return _Graph(tuple(graph), owned, uncached, tuple(partial), tuple(detected))


@dataclass(frozen=True, slots=True)
class _Receipts:
    received: list[engine.Received]
    unmatched: list[int]
    without_txid: list[int]


def _received(conn: Connection, graph: _Graph, as_of: Tip | None, first_seen: dict[str, int]) -> _Receipts:
    """Each recorded withdrawal from a custodian's account into a self-custody one, as the outputs it
    paid the destination. `first_seen` is each txid's lowest height in the user's cached activity,
    settled or not."""
    try:
        stored = events.events(conn)
    except events.EventError as err:  # its fixed message names the remedy (T-408)
        raise ImportRefused(str(err)) from None
    tax_accounts = accounts.tax_accounts(conn)
    custodian = {a.id: a.entity_id for a in tax_accounts}
    self_custody = {a.id for a in tax_accounts if a.kind == "self_custody"}
    out = _Receipts([], [], [])
    for s in stored:
        e = s.event
        k = custodian.get(e.account)
        if e.kind != "withdrawal" or k is None or e.to not in self_custody:
            continue  # no payer; or into another custodian's account, where no owned output is paid
        if e.txid is None:
            out.without_txid.append(s.id)
            continue
        paid = [
            o for o, account in sorted(graph.owned.items()) if o.startswith(f"{e.txid}:") and account == e.to
        ]
        out.received.extend(engine.Received(o, str(k)) for o in paid)
        if paid or as_of is None:
            continue  # nothing is matched before a sync has finished
        if e.txid in first_seen and first_seen[e.txid] > as_of.height:
            continue  # the cache shows it only in a catch-up's blocks, above `as_of`
        out.unmatched.append(s.id)
    return out


def _read(conn: Connection) -> Plan:
    as_of = last_tip(conn)
    owners = {a.script_hex: a for a in accounts.addresses(conn)}
    own = {s: chain_cache.activity_for(conn, s) for s, a in sorted(owners.items()) if a.entity_id == ME}
    tagged = {s: chain_cache.activity_for(conn, s) for s, a in sorted(owners.items()) if a.entity_id != ME}
    graph = _graph(conn, owners, _activity(own, tagged, as_of))
    first_seen: dict[str, int] = {}
    for activity in own.values():
        for e in activity:
            first_seen[e.txid] = min(first_seen.get(e.txid, e.height), e.height)
    receipts = _received(conn, graph, as_of, first_seen)
    names = {e.id: e.name for e in accounts.entities(conn)}
    identity = frozenset(str(e.id) for e in accounts.entities(conn) if e.knows_identity)
    try:
        held = overrides.holding(conn)
        given = [engine.Override(f"{o.txid}:{o.vout}", str(o.entity_id), o.present) for o in held]
        result = engine.doxx(graph.txs, identity, receipts.received, given)
    except engine.DoxxError:
        raise ImportRefused("the cached chain data doesn't form one history; sync again") from None
    links: dict[str, list[Link]] = {}
    for t in result.tags:
        links.setdefault(t.outpoint, []).append(_link(t))
    suppressed = tuple(Suppressed(_outpoint(t.outpoint), _link(t)) for t in result.suppressed)
    scanned = scanned_to(conn)
    grouped: dict[tuple[int, ...], list[Coin]] = {}
    for u in own_utxos(conn, activity=own, scanned=scanned):
        mine = tuple(links.get(f"{u.txid}:{u.vout}", ()))
        grouped.setdefault(tuple(sorted({link.entity_id for link in mine})), []).append(Coin(u, mine))
    groups = tuple(
        Group(k, sum(c.utxo.sats for c in coins), tuple(coins)) for k, coins in sorted(grouped.items())
    )
    suggestions = tuple(Suggestion(_outpoint(s.outpoint), int(s.entity), s.txid) for s in result.suggested)
    unresolved = tuple(
        Unresolved(_outpoint(u.outpoint), int(u.entity), u.why, u.kind) for u in result.unresolved
    )
    named = {k for g in groups for k in g.entity_ids} | {s.entity_id for s in suggestions}
    named |= {u.entity_id for u in unresolved} | {o.entity_id for o in held}
    named |= {s.link.entity_id for s in suppressed}
    incomplete = tuple(s for s in own if as_of is None or s not in scanned or scanned[s] < as_of.height)
    catching_up = scan_target(conn) is not None and reference_tip(conn) != as_of
    return Plan(
        as_of,
        catching_up,
        as_of is not None and not catching_up and not incomplete,
        {k: names[k] for k in sorted(named)},
        groups,
        suggestions,
        unresolved,
        graph.uncached,
        graph.partial,
        graph.detected,
        incomplete,
        tuple(receipts.unmatched),
        tuple(receipts.without_txid),
        tuple(held),
        suppressed,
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
