"""Caching the transactions the stored events and lot links name (PLAN §7, M6; ADR 0041; THREAT_MODEL
T-201, T-205, T-207, T-506, T-508; #372). The node is a fake: through RPC for a whole sync, and as
replaced `chain/` functions for the guards. Synthetic data only."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from coinacct.chain import reorg, txs
from coinacct.domain.chain import Outpoint, Tx, TxIn, TxOut
from coinacct.rpc import RpcCallError, RpcTransportError
from coinacct.services import chain_sync, named_txs
from coinacct.services.named_txs import MAX_CALLS, MAX_FETCHES, NamedTxs, cache_named, named_txids
from coinacct.storage import accounts as ac
from coinacct.storage import chain_cache as cc
from coinacct.storage import events as ev
from coinacct.storage import tracing as tr
from coinacct.storage.chain_state import Tip, record_chain, set_tip
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import DbBusy, open_db
from tests.unit.services.test_chain_sync import Node, bh

AT = "2026-10-14T12:00:00+00:00"
D = Decimal
TIP_HEIGHT = 500
TIP = Tip(bh(TIP_HEIGHT), TIP_HEIGHT)
MOVED = Tip(bh(TIP_HEIGHT + 1), TIP_HEIGHT + 1)
WALLET_SCRIPT = "0014" + "11" * 20
STRANGER = "0014" + "33" * 20
BOUGHT = datetime(2024, 1, 2, 12, tzinfo=UTC)
SPENT = datetime(2025, 3, 1, 12, tzinfo=UTC)
NO_RPC: Any = object()  # with `FakeChain`, the node is never called directly


def h(n: int) -> str:
    return f"{n + 2_000:064x}"  # apart from the fake node's block hashes


LINKED, SPEND, SALE, UNLINKED_BUY = h(1), h(2), h(5), h(6)
COINBASE = f"{9_999:064x}"  # each fake block's first transaction


def listed(blockhash: str, known: dict[str, Any]) -> list[str]:
    """A fake block's txids, as `getblock <hash> 1` lists them: its coinbase first, then the known
    transactions confirmed in it, by txid."""
    return [COINBASE, *sorted(t for t, x in known.items() if isinstance(x, Tx) and x.blockhash == blockhash)]


def tx(txid: str, *, height: int | None = 400, spent: bool = True) -> Tx:
    """A transaction paying the wallet and a stranger, confirmed in block `height` (None: in the
    mempool); `spent=False` leaves its input's spent output out, as Core may."""
    return Tx(
        txid,
        None if height is None else bh(height),
        0 if height is None else TIP_HEIGHT - height + 1,
        None if height is None else int(BOUGHT.timestamp()),
        (
            TxIn(
                Outpoint(h(99), 0),
                0xFFFFFFFD,
                TxOut(5_000, STRANGER, "witness_v0_keyhash") if spent else None,
            ),
        ),
        (TxOut(1_000, WALLET_SCRIPT, "witness_v0_keyhash"), TxOut(3_900, STRANGER, "witness_v0_keyhash")),
    )


def core_json(t: Tx) -> dict[str, Any]:
    """`t` as Core's `getrawtransaction <txid> 2` answers."""

    def out(o: TxOut) -> dict[str, Any]:
        return {"value": D(o.sats).scaleb(-8), "scriptPubKey": {"hex": o.script_hex, "type": o.script_type}}

    vin = []
    for i in t.inputs:
        assert i.prevout is not None
        vin.append(
            {
                "txid": i.prevout.txid,
                "vout": i.prevout.vout,
                "sequence": i.sequence,
                **({} if i.spent is None else {"prevout": out(i.spent)}),
            }
        )
    confirmed = {} if t.blockhash is None else {"blockhash": t.blockhash, "blocktime": t.block_time}
    return {
        "txid": t.txid,
        "confirmations": t.confirmations,
        **confirmed,
        "vin": vin,
        "vout": [{"n": n, **out(o)} for n, o in enumerate(t.outputs)],
    }


class TxNode(Node):
    """The chain sync's fake node, which also answers `getrawtransaction` from `txs`."""

    def __init__(self, tip: int, known: dict[str, Tx]) -> None:
        super().__init__(tip)
        self.known = known

    def call(self, method: str, params: Any = ()) -> Any:
        if method == "getblock":
            self.calls.append((method, params))
            return {"hash": params[0], "confirmations": 1, "tx": listed(params[0], self.known)}
        if method != "getrawtransaction":
            return super().call(method, params)
        self.calls.append((method, params))
        if params[0] not in self.known:
            raise RpcCallError(method, txs.RPC_NOT_FOUND, "No such mempool or blockchain transaction")
        return core_json(self.known[params[0]])


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    c = open_db(open_data_dir(str(d)))
    record_chain(c, "regtest")
    set_tip(c, TIP)
    wallet = ac.add_tax_account(c, "Wallet", "self_custody")
    exchange = ac.add_tax_account(
        c, "Exchange", "custodial", entity_id=ac.add_entity(c, "An exchange", "exchange")
    )
    ac.add_addresses(c, [(WALLET_SCRIPT, None)], entity_id=1, tax_account_id=wallet, source="manual")
    tr.set_tracking_start(c, wallet, datetime(2020, 1, 1, tzinfo=UTC), at=AT)
    buy = ev.add_event(c, ev.Event("buy", wallet, BOUGHT, 1_000, D("10.00")), at=AT)
    tr.add_link(c, buy, tr.Link(LINKED, 0, 1_000), at=AT)
    ev.add_event(c, ev.Event("spend", wallet, SPENT, 600, D("30.00"), txid=SPEND), at=AT)
    # neither is looked up by the ledger: an exchange's sale, and a wallet's buy without a link
    ev.add_event(c, ev.Event("buy", exchange, BOUGHT, 500, D("5.00")), at=AT)
    ev.add_event(c, ev.Event("sell", exchange, SPENT, 500, D("20.00"), txid=SALE), at=AT)
    ev.add_event(c, ev.Event("buy", wallet, BOUGHT, 700, D("7.00"), txid=UNLINKED_BUY), at=AT)
    yield c
    c.close()


class FakeChain:
    """Stands in for `chain.reorg.node_tip` and `chain.txs.fetch_tx`/`fill_prevouts`, recording calls."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tips: list[Tip] = [TIP]
        self.known: dict[str, Tx | Exception] = {LINKED: tx(LINKED), SPEND: tx(SPEND, height=450)}
        self.filled: dict[str, Tx] = {}
        self.calls: list[str] = []
        monkeypatch.setattr(reorg, "node_tip", self.node_tip)
        monkeypatch.setattr(txs, "fetch_tx", self.fetch_tx)
        monkeypatch.setattr(txs, "fill_prevouts", self.fill_prevouts)
        monkeypatch.setattr(txs, "block_txids", self.block_txids)

    def node_tip(self, rpc: Any) -> Tip:
        self.calls.append("node_tip")
        return self.tips.pop(0) if len(self.tips) > 1 else self.tips[0]

    def fetch_tx(self, rpc: Any, txid: str, blockhash: str | None = None) -> Tx:
        assert blockhash is None  # by `txindex`, as the graph view fetches
        self.calls.append(f"fetch {txid}")
        found = self.known.get(txid, txs.TxNotFoundError("the node doesn't have this transaction"))
        if isinstance(found, Exception):
            raise found
        return found

    def block_txids(self, rpc: Any, blockhash: str) -> tuple[str, ...]:
        self.calls.append(f"block {blockhash}")
        return tuple(listed(blockhash, {**self.known, **self.filled}))

    def fill_prevouts(self, rpc: Any, t: Tx) -> Tx:
        self.calls.append(f"fill {t.txid}")
        return self.filled.get(t.txid, t)

    def fetched(self) -> list[str]:
        return [c.removeprefix("fetch ") for c in self.calls if c.startswith("fetch ")]


def whole(conn: sqlite3.Connection, txid: str) -> bool:
    copies = cc.cached_txs(conn, txid)
    return len(copies) == 1 and all(i.spent is not None for i in copies[0].inputs)


def test_a_sync_caches_the_transactions_events_and_links_name_t508(conn: sqlite3.Connection) -> None:
    """A wallet spend's and a link's transactions are cached whole by the sync, at their blocks'
    heights; an exchange's sale and a wallet buy without a link aren't asked for."""
    node = TxNode(TIP_HEIGHT, {LINKED: tx(LINKED), SPEND: tx(SPEND, height=450)})
    result = chain_sync.sync(node, conn, [])
    assert result.named == NamedTxs(cached=2)
    assert whole(conn, LINKED) and whole(conn, SPEND)
    assert cc.cached_txs(conn, SPEND)[0].confirmations == TIP_HEIGHT - 450 + 1
    asked = [p[0] for m, p in node.calls if m == "getrawtransaction"]
    assert sorted(asked) == [LINKED, SPEND]  # never SALE or UNLINKED_BUY
    again = chain_sync.sync(node, conn, [])  # all cached: nothing to ask
    assert again.named == NamedTxs()
    assert [p[0] for m, p in node.calls if m == "getrawtransaction"] == asked


def test_the_named_txids_are_a_self_custody_accounts_leaving_events_and_every_link(
    conn: sqlite3.Connection,
) -> None:
    assert named_txids(conn) == sorted([LINKED, SPEND])


def test_a_transaction_paying_or_spending_from_a_self_custody_script_is_named_adr0041(
    conn: sqlite3.Connection,
) -> None:
    """A coin received into a self-custody account is passed to the engine (`Received`, ADR 0041 §4), so
    the transaction paying it is cached, as is one spending the wallet's coin, which may be a
    transaction no stored event names (ADR 0041 §2); one paying a script of no account (another
    entity's) isn't."""
    other = ac.add_entity(conn, "Someone", "person")
    ac.add_addresses(conn, [(STRANGER, None)], entity_id=other, tax_account_id=None, source="manual")
    cc.put_activity(
        conn,
        [
            cc.Activity("receive", WALLET_SCRIPT, h(70), 0, 5_000, bh(300), 300),
            cc.Activity("receive", STRANGER, h(71), 0, 5_000, bh(300), 300),
            cc.Activity("spend", WALLET_SCRIPT, h(72), 0, 5_000, bh(310), 310, Outpoint(h(70), 0)),
        ],
        TIP,
    )
    assert named_txids(conn) == sorted([LINKED, SPEND, h(70), h(72)])


def test_a_wallet_without_a_tracking_start_names_no_received_transaction_adr0041(
    conn: sqlite3.Connection,
) -> None:
    """The ledger passes no coin received into it (it blocks as `no_tracking_start`), so the sync
    caches none of them."""
    wallet = next(a.id for a in ac.tax_accounts(conn) if a.kind == "self_custody")
    tr.clear_tracking_start(conn, wallet, at=AT)
    cc.put_activity(conn, [cc.Activity("receive", WALLET_SCRIPT, h(70), 0, 5_000, bh(300), 300)], TIP)
    assert h(70) not in named_txids(conn)


def test_a_wallet_whose_method_tracing_doesnt_support_names_its_received_transactions_adr0041(
    conn: sqlite3.Connection,
) -> None:
    """A coin from outside into such a wallet blocks it, with or without a tracking start (§3): the
    sync caches the transaction, so the ledger can tell such a coin from a self-transfer's."""
    specific = ac.add_tax_account(conn, "Picked", "self_custody", standing_method="specific")
    ac.add_addresses(conn, [(STRANGER, None)], entity_id=1, tax_account_id=specific, source="manual")
    cc.put_activity(conn, [cc.Activity("receive", STRANGER, h(70), 0, 5_000, bh(300), 300)], TIP)
    assert h(70) in named_txids(conn)


def test_a_transaction_already_cached_isnt_asked_for_again(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It isn't fetched again; only its position in its block, which the cache doesn't hold yet, is
    asked for (ADR 0046 §5)."""
    chain = FakeChain(monkeypatch)
    cc.put_tx(conn, tx(LINKED), 400, TIP)
    assert cache_named(NO_RPC, conn) == NamedTxs(cached=1, positioned=1)
    assert chain.fetched() == [SPEND]
    assert (cc.position(conn, LINKED, bh(400)), cc.position(conn, SPEND, bh(450))) == (1, 1)
    assert cache_named(NO_RPC, conn) == NamedTxs()  # nothing left to ask


def test_a_copy_cached_without_spent_outputs_is_asked_for_again_and_completed_t508(
    conn: sqlite3.Connection,
) -> None:
    """A copy the graph view cached as Core sent it, missing a spent output, is one the ledger can't
    use (`Tx.whole`): the sync asks for it again and completes the row in place (`put_tx`)."""
    cc.put_tx(conn, tx(LINKED, spent=False), 400, TIP)
    cc.put_tx(conn, tx(SPEND, height=450), 450, TIP)  # whole: not fetched, only placed in its block
    assert named_txids(conn) == [LINKED, SPEND]
    node = TxNode(TIP_HEIGHT, {LINKED: tx(LINKED), SPEND: tx(SPEND, height=450)})
    result = chain_sync.sync(node, conn, [])
    assert result.named == NamedTxs(cached=1, positioned=1)
    assert [p[0] for m, p in node.calls if m == "getrawtransaction"] == [LINKED]
    assert whole(conn, LINKED) and cc.cached_txs(conn, LINKED) == [tx(LINKED)]
    assert named_txids(conn) == []


def test_a_cached_coinbase_isnt_asked_for_again(conn: sqlite3.Connection) -> None:
    """A coinbase is never whole, having nothing to spend: asking again could add nothing, so it isn't
    fetched every sync (the ledger blocks a link to it as `bad_link`)."""
    t = tx(LINKED)
    coinbase = Tx(t.txid, t.blockhash, t.confirmations, t.block_time, (TxIn(None, 0xFFFFFFFF),), t.outputs)
    assert coinbase.coinbase and not coinbase.whole
    cc.put_tx(conn, coinbase, 400, TIP)
    assert named_txids(conn) == [LINKED, SPEND]  # its position isn't known yet
    cc.put_position(conn, LINKED, bh(400), 0, TIP)
    assert named_txids(conn) == [SPEND]


@pytest.mark.parametrize(
    "tips",
    [
        [TIP, MOVED],  # a block arrived during the fetch
        [MOVED, TIP],  # the node's tip went back to the cache's (a reorg) during the fetch
    ],
)
def test_a_tip_that_moves_during_a_fetch_caches_nothing_and_stops_t207(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, tips: list[Tip]
) -> None:
    """The tip is read before the fetch and after it: a change between them (a new block, or a reorg)
    stops the step, with nothing cached, even at the cache's own tip: the transaction's confirmations
    may count from the other one. The next sync catches up first."""
    chain = FakeChain(monkeypatch)
    chain.tips = list(tips)
    result = cache_named(NO_RPC, conn)
    assert result == NamedTxs(left=1, stopped=True) and not result.more
    assert cc.cached_txs(conn, LINKED) == [] and cc.cached_txs(conn, SPEND) == []
    assert len(chain.fetched()) == 1  # nothing more is asked once the chain moved


def test_more_confirmations_than_the_tip_has_blocks_are_refused(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block height below zero can't be cached: the reply is refused, never written."""
    chain = FakeChain(monkeypatch)
    t = tx(SPEND)
    chain.known[SPEND] = Tx(t.txid, t.blockhash, TIP_HEIGHT + 2, t.block_time, t.inputs, t.outputs)
    assert cache_named(NO_RPC, conn) == NamedTxs(cached=1, refused=1)
    assert cc.cached_txs(conn, SPEND) == []


def test_a_node_tip_ahead_of_the_caches_caches_nothing_t207(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A still tip that isn't the cache's reference tip yet (the catch-up didn't finish): nothing is
    cached, since rows are written only at the reference tip."""
    chain = FakeChain(monkeypatch)
    chain.tips = [MOVED]
    assert cache_named(NO_RPC, conn) == NamedTxs(left=1, stopped=True)
    assert cc.cached_txs(conn, LINKED) == [] and cc.cached_txs(conn, SPEND) == []


def test_a_transaction_in_the_mempool_is_never_cached_t207(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain = FakeChain(monkeypatch)
    chain.known[SPEND] = tx(SPEND, height=None)
    assert cache_named(NO_RPC, conn) == NamedTxs(cached=1, unconfirmed=1)
    assert cc.cached_txs(conn, SPEND) == [] and whole(conn, LINKED)
    assert f"fill {SPEND}" not in chain.calls  # an unconfirmed one isn't completed either


def test_a_transaction_txindex_places_in_a_stale_block_isnt_cached_t207(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`txindex` can name a block that left the active chain, with no confirmations: not found."""
    chain = FakeChain(monkeypatch)
    stale = tx(SPEND)
    chain.known[SPEND] = Tx(stale.txid, stale.blockhash, 0, None, stale.inputs, stale.outputs)
    assert cache_named(NO_RPC, conn) == NamedTxs(cached=1, not_found=1)
    assert cc.cached_txs(conn, SPEND) == []


@pytest.mark.parametrize(
    "error",
    [
        txs.TxNotFoundError("the node doesn't have this transaction"),
        txs.StaleBlockError("that block is no longer in the active chain"),
    ],
)
def test_a_txid_the_node_doesnt_have_is_skipped(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Not fatal: the others are still cached, and the ledger blocks that one (`no_transaction`)."""
    chain = FakeChain(monkeypatch)
    chain.known[LINKED] = error
    assert cache_named(NO_RPC, conn) == NamedTxs(cached=1, not_found=1)
    assert cc.cached_txs(conn, LINKED) == [] and whole(conn, SPEND)


@pytest.mark.parametrize(
    "error",
    [txs.MalformedTxError("an amount isn't a decimal number"), txs.BudgetExceededError("too many parents")],
)
def test_a_reply_that_cant_be_used_is_skipped(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    chain = FakeChain(monkeypatch)
    chain.known[LINKED] = error
    assert cache_named(NO_RPC, conn) == NamedTxs(cached=1, refused=1)
    assert whole(conn, SPEND)


def test_spent_outputs_core_left_out_are_filled_in_before_caching(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ledger needs every input's spent output (`_one`), so a copy without them is completed first."""
    chain = FakeChain(monkeypatch)
    chain.known[SPEND] = tx(SPEND, height=450, spent=False)
    chain.filled[SPEND] = tx(SPEND, height=450)
    assert cache_named(NO_RPC, conn) == NamedTxs(cached=2)
    assert whole(conn, SPEND)


def test_the_fetches_per_sync_are_bounded_and_the_rest_wait_t205(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At most `limit` transactions per step (`MAX_FETCHES` by default); what's left asks for another
    sync (`more`), and the next step gets on with it."""
    assert MAX_FETCHES == 100
    chain = FakeChain(monkeypatch)
    first = cache_named(NO_RPC, conn, limit=1)
    assert first == NamedTxs(cached=1, left=1) and first.more
    assert len(chain.fetched()) == 1
    second = cache_named(NO_RPC, conn, limit=1)
    assert second == NamedTxs(cached=1) and not second.more
    assert sorted(chain.fetched()) == [LINKED, SPEND]


def test_txids_the_node_refuses_dont_ask_for_more_syncs_t205(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without progress, the rest waits for the next tip: no sync loop on txids the node lacks."""
    chain = FakeChain(monkeypatch)
    chain.known = {}
    result = cache_named(NO_RPC, conn, limit=1)
    assert result == NamedTxs(not_found=1, left=1) and not result.more


def test_the_order_rotates_with_the_tip_so_refused_txids_cant_hold_the_bound_t205(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two txids the node lacks, a bound of one: each tip starts at another place in the list."""
    chain = FakeChain(monkeypatch)
    chain.known = {}
    cache_named(NO_RPC, conn, limit=1)  # an even tip height: from the first
    set_tip(conn, MOVED)
    chain.tips = [MOVED]
    cache_named(NO_RPC, conn, limit=1)  # an odd one: from the second
    assert chain.fetched() == [LINKED, SPEND]


def test_a_cancel_stops_before_the_next_fetch_t212(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain = FakeChain(monkeypatch)
    checks: list[bool] = []

    def cancelled() -> bool:
        checks.append(True)
        return len(checks) > 1  # cancelled after the first fetch

    result = cache_named(NO_RPC, conn, cancelled)
    assert result == NamedTxs(cached=1, left=1, stopped=True) and not result.more
    assert len(chain.fetched()) == 1


def test_a_cancelled_sync_caches_nothing_t212(conn: sqlite3.Connection) -> None:
    node = TxNode(TIP_HEIGHT, {LINKED: tx(LINKED), SPEND: tx(SPEND, height=450)})
    result = chain_sync.sync(node, conn, [], lambda: True)
    assert result.named is None
    assert not [m for m, _ in node.calls if m == "getrawtransaction"]


def test_a_node_error_stops_the_step_logged_by_class_only_t201(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The sync isn't failed: its confirmed progress stands, and the next sync goes on."""
    chain = FakeChain(monkeypatch)
    chain.known[LINKED] = RpcTransportError(f"getrawtransaction {LINKED}: connection reset")
    with caplog.at_level(logging.WARNING):
        result = cache_named(NO_RPC, conn)
    assert result == NamedTxs(left=2, stopped=True)
    assert "RpcTransportError" in caplog.text and LINKED not in caplog.text


def test_a_node_error_during_a_sync_doesnt_fail_it_t201(conn: sqlite3.Connection) -> None:
    class Failing(TxNode):
        def call(self, method: str, params: Any = ()) -> Any:
            if method == "getrawtransaction":
                raise RpcCallError(method, -1, f"something about {params[0]}")
            return super().call(method, params)

    result = chain_sync.sync(Failing(TIP_HEIGHT, {}), conn, [])
    assert result.complete and result.named == NamedTxs(left=2, stopped=True)


def test_a_damaged_event_stops_the_step_without_failing_the_sync_t408(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """The ledger shows the remedy for a damaged row; the sync goes on without caching."""
    conn.execute("UPDATE event SET usd = '1.001'")  # bypassing the module: damage it would refuse
    with caplog.at_level(logging.WARNING):
        assert cache_named(NO_RPC, conn) == NamedTxs(stopped=True)
    assert "EventError" in caplog.text


def test_with_nothing_named_the_node_isnt_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = tmp_path / "empty"
    d.mkdir(mode=0o700)
    c = open_db(open_data_dir(str(d)))
    record_chain(c, "regtest")
    chain = FakeChain(monkeypatch)
    assert cache_named(NO_RPC, c) == NamedTxs() and chain.calls == []
    c.close()


def many_parents(txid: str, n: int, *, spent: bool) -> Tx:
    """`tx(txid)` spending output 0 of `n` distinct parents (`parent(k)`), with the spent outputs left
    out unless `spent`."""
    t = tx(txid, height=450)
    paid = TxOut(1_000, STRANGER, "witness_v0_keyhash")
    inputs = tuple(TxIn(Outpoint(parent(k), 0), 0xFFFFFFFD, paid if spent else None) for k in range(n))
    return Tx(t.txid, t.blockhash, t.confirmations, t.block_time, inputs, t.outputs)


def parent(k: int) -> str:
    return h(100 + k)


def node_with_parents(n: int) -> TxNode:
    known = {LINKED: tx(LINKED), SPEND: many_parents(SPEND, n, spent=False)}
    known |= {parent(k): tx(parent(k)) for k in range(n)}
    return TxNode(TIP_HEIGHT, known)


def test_the_node_calls_counted_are_the_ones_chain_makes_t205(conn: sqlite3.Connection) -> None:
    """Through the real `chain/` code: the initial tip read (three calls), and for each transaction one
    fetch, one per distinct parent filled in, a three-call tip read, and one `getblock` for its block's
    position list (ADR 0046 §5). The budget counts exactly these, so a step never makes more than
    `MAX_CALLS`."""
    assert MAX_CALLS == 1_000
    node = node_with_parents(10)
    assert cache_named(node, conn, calls=3 + 5 + 15) == NamedTxs(cached=2)
    assert len(node.calls) == 3 + 5 + 15
    assert [m for m, _ in node.calls].count("getblock") == 2  # blocks 400 and 450
    assert whole(conn, SPEND)


def test_spent_output_fetches_that_dont_fit_end_the_step_for_the_next_sync_t205(
    conn: sqlite3.Connection,
) -> None:
    """A transaction whose parents don't fit in what's left of the budget isn't filled in: the step
    ends there, within the budget, and asks for another sync; with a whole budget it is cached."""
    node = node_with_parents(10)
    first = cache_named(node, conn, calls=20)  # 3 + 5 for LINKED, then 1 + 10 + 3 > 12 left
    assert first == NamedTxs(cached=1, left=1) and first.more
    assert len(node.calls) == 3 + 5 + 1 <= 20
    assert [p[0] for m, p in node.calls if m == "getrawtransaction"] == [LINKED, SPEND]  # no parent
    assert cc.cached_txs(conn, SPEND) == []
    second = cache_named(node, conn, calls=20)
    assert second == NamedTxs(cached=1) and whole(conn, SPEND)


def test_a_transaction_whose_parents_could_never_fit_is_refused_t205(conn: sqlite3.Connection) -> None:
    """More parents than a whole step's budget allows: refused before any is fetched, not asked for
    every sync, and the step goes on."""
    node = node_with_parents(15)  # 3 + 1 + 15 + 3 > 20
    assert cache_named(node, conn, calls=20) == NamedTxs(cached=1, refused=1)
    assert [p[0] for m, p in node.calls if m == "getrawtransaction"] == [LINKED, SPEND]
    assert cc.cached_txs(conn, SPEND) == []


def test_a_budget_spent_on_fetches_leaves_the_rest_for_the_next_sync_t205(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain = FakeChain(monkeypatch)
    result = cache_named(NO_RPC, conn, calls=3 + 4 + 3)  # room for one transaction, not two
    assert result == NamedTxs(cached=1, left=1) and result.more
    assert chain.fetched() == [LINKED]


def test_successive_tips_ask_for_different_whole_batches_t205(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nine txids the node lacks, three per step: three successive tips ask for all nine, each once,
    so a txid far down the list never waits for about as many blocks as there are txids."""
    wallet = next(a.id for a in ac.tax_accounts(conn) if a.kind == "self_custody")
    for k in range(7):
        ev.add_event(conn, ev.Event("spend", wallet, SPENT, 1, D("0.01"), txid=h(20 + k)), at=AT)
    wanted = named_txids(conn)
    assert len(wanted) == 9
    chain = FakeChain(monkeypatch)
    chain.known = {}
    batches = []
    for height in (TIP_HEIGHT, TIP_HEIGHT + 1, TIP_HEIGHT + 2):
        tip = Tip(bh(height), height)
        set_tip(conn, tip)
        chain.tips = [tip]
        start = len(chain.fetched())
        assert cache_named(NO_RPC, conn, limit=3) == NamedTxs(not_found=3, left=6)
        batches.append(chain.fetched()[start:])
    assert sorted(t for b in batches for t in b) == wanted
    assert all(len(b) == 3 for b in batches)


@pytest.mark.parametrize(
    "case",
    [
        "a cached copy that can't change",  # at another height, so `put_tx` can't complete it
        "a height the tip's block doesn't have",  # one confirmation, in another block than the tip
    ],
)
def test_a_copy_the_user_db_refuses_is_skipped_and_the_step_goes_on_t207(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    """A non-busy `DbError` from `put_tx` refuses that txid only: the later ones are still cached, so
    one bad row or reply can't stop the step every sync. Logged by class only (T-201)."""
    chain = FakeChain(monkeypatch)
    if case.startswith("a cached copy"):
        cc.put_tx(conn, tx(LINKED, spent=False), 399, TIP)
    else:
        t = tx(LINKED)
        chain.known[LINKED] = Tx(t.txid, t.blockhash, 1, t.block_time, t.inputs, t.outputs)
    with caplog.at_level(logging.WARNING):
        assert cache_named(NO_RPC, conn) == NamedTxs(cached=1, refused=1)
    assert whole(conn, SPEND)
    assert "DbError" in caplog.text and LINKED not in caplog.text


def test_a_busy_user_db_still_stops_the_step(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeChain(monkeypatch)

    def busy(*_: object) -> None:
        raise DbBusy("the user DB is busy; try again in a moment")

    monkeypatch.setattr(cc, "put_tx", busy)
    assert cache_named(NO_RPC, conn) == NamedTxs(left=2, stopped=True)


def sqlite_error(name: str) -> sqlite3.OperationalError:
    e = sqlite3.OperationalError(f"disk I/O error near {LINKED}")  # a message that names user data
    e.sqlite_errorname = name
    return e


def test_a_raw_sqlite_error_reading_the_names_doesnt_fail_the_sync_t201(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A non-busy `OperationalError` in the snapshot, after SQLite rolled the transaction back: the
    step stops, logged by SQLite's code name only, and the `COMMIT` doesn't hide that first error."""
    chain = FakeChain(monkeypatch)
    read = ev.events

    def failing(c: sqlite3.Connection) -> Any:
        read(c)
        c.execute("ROLLBACK")  # as SQLite does on some errors
        raise sqlite_error("SQLITE_IOERR")

    monkeypatch.setattr(ev, "events", failing)
    with caplog.at_level(logging.WARNING):
        result = cache_named(NO_RPC, conn)
    assert result == NamedTxs(stopped=True) and chain.calls == []
    assert "SQLITE_IOERR" in caplog.text and LINKED not in caplog.text and "disk" not in caplog.text
    assert not conn.in_transaction


def test_a_raw_sqlite_error_reading_the_reference_tip_doesnt_fail_the_sync(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain = FakeChain(monkeypatch)

    def failing(_: sqlite3.Connection) -> Tip:
        raise sqlite_error("SQLITE_CORRUPT")

    monkeypatch.setattr(cc, "reference_tip", failing)
    assert cache_named(NO_RPC, conn) == NamedTxs(stopped=True) and chain.calls == []


def test_a_raw_sqlite_error_caching_a_transaction_doesnt_fail_the_sync_t201(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    FakeChain(monkeypatch)

    def failing(*_: object) -> None:
        raise sqlite_error("SQLITE_FULL")

    monkeypatch.setattr(cc, "put_tx", failing)
    with caplog.at_level(logging.WARNING):
        assert cache_named(NO_RPC, conn) == NamedTxs(left=2, stopped=True)
    assert "SQLITE_FULL" in caplog.text and LINKED not in caplog.text and "disk" not in caplog.text


# --- Positions in the block (ADR 0046 §5) -------------------------------------------------------------


def test_each_cached_transaction_gets_its_position_and_one_block_is_asked_once(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain = FakeChain(monkeypatch)
    chain.known[SPEND] = tx(SPEND)  # in block 400 too
    assert cache_named(NO_RPC, conn) == NamedTxs(cached=2)
    assert [c for c in chain.calls if c.startswith("block ")] == [f"block {bh(400)}"]  # once for both
    assert (cc.position(conn, LINKED, bh(400)), cc.position(conn, SPEND, bh(400))) == (1, 2)
    assert named_txids(conn) == []


def test_a_step_keeps_only_its_batchs_positions_from_a_block_list_t205(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block's list can hold 100,000 txids: the step keeps the positions of the txids it may ask
    about and drops the rest, so what it holds stays one position per txid of its batch."""
    chain = FakeChain(monkeypatch)
    crowd = [f"{n:064x}" for n in range(10_000, 10_500)]  # other transactions in the same block
    chain.block_txids = lambda rpc, blockhash: (COINBASE, *crowd, *listed(blockhash, chain.known)[1:])  # type: ignore[method-assign]
    monkeypatch.setattr(txs, "block_txids", chain.block_txids)
    steps: list[named_txs._Calls] = []
    real = named_txs._Calls

    def kept(budget: int, batch: Any = ()) -> named_txs._Calls:
        steps.append(real(budget, batch))
        return steps[-1]

    monkeypatch.setattr(named_txs, "_Calls", kept)
    assert cache_named(NO_RPC, conn) == NamedTxs(cached=2)
    (step,) = steps
    # each block: the batch's own txid only, at its place after the crowd
    assert step.blocks == {bh(400): {LINKED: 501}, bh(450): {SPEND: 501}}
    assert (cc.position(conn, LINKED, bh(400)), cc.position(conn, SPEND, bh(450))) == (501, 501)


def test_a_block_that_left_the_active_chain_gives_no_position_t207(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain = FakeChain(monkeypatch)

    def stale(rpc: Any, blockhash: str) -> tuple[str, ...]:
        raise txs.StaleBlockError("that block is no longer in the active chain")

    monkeypatch.setattr(txs, "block_txids", stale)
    assert cache_named(NO_RPC, conn) == NamedTxs(not_found=2)
    assert len(cc.cached_txs(conn, LINKED)) == 1 and cc.position(conn, LINKED, bh(400)) is None
    assert named_txids(conn) == sorted([LINKED, SPEND])  # asked for again next sync
    assert chain.fetched() == [LINKED, SPEND]


@pytest.mark.parametrize(
    "listing",
    [
        pytest.param(lambda rpc, b: (COINBASE,), id="not-listed"),
        pytest.param(lambda rpc, b: (h(1), COINBASE), id="a-non-coinbase-at-0"),
    ],
)
def test_a_list_without_the_transaction_or_a_position_the_cache_refuses_is_refused(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, listing: Any
) -> None:
    FakeChain(monkeypatch).known.pop(SPEND)
    monkeypatch.setattr(txs, "block_txids", listing)
    result = cache_named(NO_RPC, conn)
    assert (result.refused, result.cached) == (1, 0)
    assert cc.position(conn, LINKED, bh(400)) is None


def test_a_damaged_stored_position_refuses_its_txid_alone_and_the_step_goes_on_t408(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A position `put_position` couldn't have written (here 0 for a transaction that isn't a coinbase)
    refuses that txid, with no node call, and the others are still cached and placed."""
    chain = FakeChain(monkeypatch)
    cc.put_tx(conn, tx(LINKED), 400, TIP)
    conn.execute("UPDATE tx_cache SET position = 0 WHERE txid = ?", (LINKED,))  # damaged outside the app
    assert cache_named(NO_RPC, conn) == NamedTxs(cached=1, refused=1)
    assert [c for c in chain.calls if c.startswith("block ")] == [f"block {bh(450)}"]  # none for LINKED
    assert cc.position(conn, SPEND, bh(450)) == 1
    assert sorted(named_txids(conn)) == [LINKED]  # still unsettled: refused again next sync, at no cost


def test_a_malformed_block_list_is_refused_and_the_step_goes_on(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeChain(monkeypatch)
    calls: list[str] = []

    def garbled(rpc: Any, blockhash: str) -> tuple[str, ...]:
        calls.append(blockhash)
        raise txs.MalformedTxError("a block lists distinct txids")

    monkeypatch.setattr(txs, "block_txids", garbled)
    assert cache_named(NO_RPC, conn) == NamedTxs(refused=2)
    assert calls == [bh(400), bh(450)]


def test_a_budget_without_room_for_the_block_call_leaves_the_position_for_the_next_sync_t205(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fetch starts only with room for its tip read and its block's list, so a transaction is never
    cached in one step and left without its position for the next."""
    chain = FakeChain(monkeypatch)
    chain.known.pop(SPEND)
    first = cache_named(NO_RPC, conn, calls=3 + 1 + 3)  # the tip, then a fetch and a tip: no block call
    assert first == NamedTxs(left=2)
    assert chain.fetched() == [] and cc.cached_txs(conn, LINKED) == []
    assert cache_named(NO_RPC, conn, calls=3 + 1 + 3 + 1) == NamedTxs(cached=1, left=1)
    assert cc.position(conn, LINKED, bh(400)) == 1
