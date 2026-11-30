"""The graph routes (PLAN §4, M3): one transaction and what spent an output, through
`services.graph.Graph`. The node side is faked as in `unit/services/test_graph.py`. Synthetic data."""

from __future__ import annotations

import dataclasses
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from coinacct.api.app import create_app
from coinacct.api.session import Sessions
from coinacct.chain import txs
from coinacct.chain.spenders import Spend, SpendState
from coinacct.domain.chain import Outpoint, Tx, TxIn, TxOut
from coinacct.services import tags as tag_service
from coinacct.services.graph import Graph
from coinacct.services.imports import Imports
from coinacct.services.startup import NodeStatus
from coinacct.services.tags import Tagging
from coinacct.storage import accounts as ac
from coinacct.storage import chain_cache as cc
from coinacct.storage import tags
from coinacct.storage.accounts import ME
from coinacct.storage.datadir import DataDir, open_data_dir
from coinacct.storage.db import open_reader
from tests.unit.services.test_graph import MINE, TIP, FakeChain, h, tx
from tests.unit.services.test_graph import chain as chain_fixture
from tests.unit.services.test_graph import conn as conn_fixture

from .asgi import PORT, Reply, call

__all__ = ["chain_fixture", "conn_fixture"]

TOKEN = "launch-token-for-tests"
chain = chain_fixture
conn = conn_fixture


@pytest.fixture
def data(tmp_path: Path) -> DataDir:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    return open_data_dir(str(d))


class World:
    def __init__(self, data: DataDir, db: sqlite3.Connection, *, online: bool) -> None:
        self.app = create_app(
            port=PORT,
            sessions=Sessions(TOKEN),
            status=lambda: NodeStatus(online=online, chain="regtest", reasons=()),
            on_quit=lambda: None,
            graph=Graph(db, lambda: open_reader(data), object() if online else None),  # type: ignore[arg-type]
        )
        session = call(self.app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
        self.auth = {"Authorization": f"Bearer {session}"}

    def post(self, path: str, body: dict[str, Any]) -> Reply:
        return call(self.app, "POST", path, headers=self.auth, json_body=body)


@pytest.fixture
def world(data: DataDir, conn: sqlite3.Connection, chain: FakeChain) -> Iterator[World]:
    yield World(data, conn, online=True)


@pytest.mark.parametrize("path", ["/api/graph/tx", "/api/graph/spender"])
def test_every_graph_route_needs_the_session(world: World, path: str) -> None:
    assert call(world.app, "POST", path, json_body={"txid": h(1), "n": 0}).status == 401


def test_a_transaction_comes_with_its_owners(world: World, chain: FakeChain) -> None:
    chain.txs[(h(1), h(490))] = tx(1)
    reply = world.post("/api/graph/tx", {"txid": h(1), "blockhash": h(490)})
    assert reply.status == 200
    body = reply.json()
    assert body["txid"] == h(1) and body["confirmations"] == 11
    assert body["outputs"][0]["script"] == MINE and body["outputs"][0]["owner"]["label"] == "savings"
    assert body["outputs"][0]["owner"]["client_ids"] == []
    assert body["outputs"][1]["owner"] is None
    assert body["inputs"][0]["prevout"] == {"txid": h(1001), "vout": 0}
    assert body["mixing"] is None
    assert body["mixing_detected"] is False  # two outputs of different values: no CoinJoin look


def test_a_transaction_carries_the_users_mixing_flag(
    world: World, chain: FakeChain, conn: sqlite3.Connection
) -> None:
    chain.txs[(h(1), h(490))] = tx(1)
    tags.set_mixing(conn, h(1), True, at="2026-10-08T12:00:00+00:00")
    assert world.post("/api/graph/tx", {"txid": h(1), "blockhash": h(490)}).json()["mixing"] is True


def test_a_transaction_that_looks_like_a_mix_is_suggested_t504(
    world: World, chain: FakeChain, conn: sqlite3.Connection
) -> None:
    equal = tuple(TxOut(10_000, MINE, "witness_v0_keyhash") for _ in range(3))
    base = tx(1, outputs=equal)
    second = TxIn(Outpoint(h(3000), 0), 0xFFFFFFFD, TxOut(30_000, MINE, "witness_v0_keyhash"))
    chain.txs[(h(1), h(490))] = dataclasses.replace(base, inputs=(*base.inputs, second))
    body = world.post("/api/graph/tx", {"txid": h(1), "blockhash": h(490)}).json()
    assert (body["mixing"], body["mixing_detected"]) == (None, True)
    tags.set_mixing(conn, h(1), False, at="2026-10-08T12:00:00+00:00")
    body = world.post("/api/graph/tx", {"txid": h(1), "blockhash": h(490)}).json()
    assert (body["mixing"], body["mixing_detected"]) == (False, False)


def test_a_spend_and_an_unspent_snapshot(world: World, chain: FakeChain, conn: sqlite3.Connection) -> None:
    cc.put_tx(conn, tx(1), 490, TIP)
    chain.spends[Outpoint(h(1), 0)] = Spend(Outpoint(h(1), 0), SpendState.SPENT, h(2), h(495))
    chain.spends[Outpoint(h(1), 1)] = Spend(Outpoint(h(1), 1), SpendState.UNSPENT)
    chain.txs[(h(2), h(495))] = tx(2, block=495, confirmations=6, spends=Outpoint(h(1), 0))
    spent = world.post("/api/graph/spender", {"txid": h(1), "blockhash": h(490), "n": 0}).json()
    assert spent == {"state": "spent", "spending_txid": h(2), "blockhash": h(495), "as_of": None}
    unspent = world.post("/api/graph/spender", {"txid": h(1), "blockhash": h(490), "n": 1}).json()
    assert unspent["state"] == "unspent" and unspent["as_of"] == {
        "blockhash": TIP.blockhash,
        "height": TIP.height,
    }


def test_an_unknown_transaction_is_a_404_that_doesnt_repeat_it(world: World, chain: FakeChain) -> None:
    chain.raise_on_fetch = txs.TxNotFoundError("no such tx " + h(7))
    reply = world.post("/api/graph/tx", {"txid": h(7), "blockhash": None})
    assert reply.status == 404 and h(7) not in reply.body.decode()


def test_offline_an_uncached_transaction_is_a_409_t203(data: DataDir, conn: sqlite3.Connection) -> None:
    world = World(data, conn, online=False)
    reply = world.post("/api/graph/tx", {"txid": h(1), "blockhash": h(490)})
    assert reply.status == 409


@pytest.mark.parametrize(
    "body",
    [
        {"txid": "zz" * 32},
        {"txid": "AB" * 32},
        {"txid": h(1), "blockhash": "00"},
        {"txid": h(1), "extra": 1},
        {"txid": h(1), "n": -1},
    ],
)
def test_malformed_queries_are_refused_without_echo(world: World, body: dict[str, Any]) -> None:
    path = "/api/graph/spender" if "n" in body else "/api/graph/tx"
    reply = world.post(path, body)
    assert reply.status == 422 and reply.json() == {"error": "invalid request"}


# Co-spend suggestions (`doxx.cospend`, T-504): shown with the transaction, accepted only as computed.

STRANGER = "0014751e76e8199196d454941c45d1b3a323f1433bd6"  # BIP173's test program (public test data)
STRANGER_TEXT = "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080"


def cospent(n: int, *, outputs: tuple[TxOut, ...] = ()) -> Tx:
    """Transaction `n` spending the user's coin (paid to MINE) and a stranger's (unrecorded)."""
    base = tx(n, outputs=outputs)
    ins = (
        TxIn(Outpoint(h(n + 1000), 0), 0xFFFFFFFD, TxOut(70_000, MINE, "witness_v0_keyhash", "bcrt1qmine")),
        TxIn(
            Outpoint(h(n + 2000), 1), 0xFFFFFFFD, TxOut(30_000, STRANGER, "witness_v0_keyhash", STRANGER_TEXT)
        ),
    )
    return dataclasses.replace(base, inputs=ins)


class TagWorld(World):
    def __init__(self, data: DataDir, db: sqlite3.Connection) -> None:
        imports = Imports(db, lambda: open_reader(data), None)
        self.app = create_app(
            port=PORT,
            sessions=Sessions(TOKEN),
            status=lambda: NodeStatus(online=True, chain="regtest", reasons=()),
            on_quit=lambda: None,
            graph=Graph(db, lambda: open_reader(data), object()),  # type: ignore[arg-type]
            tagging=Tagging(db, lambda: open_reader(data), imports, now=lambda: "2026-11-29T12:00:00+00:00"),
        )
        session = call(self.app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
        self.auth = {"Authorization": f"Bearer {session}"}


@pytest.fixture
def tag_world(data: DataDir, conn: sqlite3.Connection, chain: FakeChain) -> TagWorld:
    return TagWorld(data, conn)


def wallet_of(conn: sqlite3.Connection) -> int:
    (mine,) = [a for a in ac.addresses(conn) if a.script_hex == MINE]
    assert mine.tax_account_id is not None
    return mine.tax_account_id


def test_a_transaction_comes_with_its_co_spend_suggestions_t504(
    world: World, chain: FakeChain, conn: sqlite3.Connection
) -> None:
    chain.txs[(h(1), h(490))] = cospent(1)
    body = world.post("/api/graph/tx", {"txid": h(1), "blockhash": h(490)}).json()
    assert body["cospend"]["withheld"] is None
    (s,) = body["cospend"]["suggestions"]
    assert s["script"] == STRANGER and s["address"] == STRANGER_TEXT
    # the candidates come once, for the whole transaction; a suggestion names only its rejected ones
    assert set(s) == {"script", "address", "rejected", "all_rejected"}
    assert (s["rejected"], s["all_rejected"]) == ([], False)
    assert body["cospend"]["candidates"] == [{"entity_id": ME, "tax_account_ids": [wallet_of(conn)]}]
    chain.txs[(h(2), h(490))] = tx(2)  # the user receives here, spends nothing: nothing co-spent
    assert world.post("/api/graph/tx", {"txid": h(2), "blockhash": h(490)}).json()["cospend"] == {
        "withheld": None,
        "candidates": [],
        "suggestions": [],
    }


def test_a_transaction_that_looks_like_a_coinjoin_says_why_it_suggests_nothing_t504(
    world: World, chain: FakeChain, conn: sqlite3.Connection
) -> None:
    equal = tuple(TxOut(33_000, "0014" + f"{k:02x}" * 20, "witness_v0_keyhash") for k in range(3))
    chain.txs[(h(1), h(490))] = cospent(1, outputs=equal)
    assert world.post("/api/graph/tx", {"txid": h(1), "blockhash": h(490)}).json()["cospend"] == {
        "withheld": "looks_like_coinjoin",
        "candidates": [{"entity_id": ME, "tax_account_ids": [wallet_of(conn)]}],
        "suggestions": [],
    }


def test_the_accept_route_needs_the_session(tag_world: TagWorld) -> None:
    assert call(tag_world.app, "POST", "/api/tags/cospend", json_body={}).status == 401


def test_a_suggestion_is_accepted_through_the_api_and_logged_as_one_t504(
    tag_world: TagWorld, chain: FakeChain, conn: sqlite3.Connection
) -> None:
    chain.txs[(h(1), h(490))] = cospent(1)
    wallet = wallet_of(conn)
    body = {
        "txid": h(1),
        "blockhash": h(490),
        "script": STRANGER,
        "entity_id": ME,
        "tax_account_id": wallet,
        "label": "co-spent",
    }
    reply = tag_world.post("/api/tags/cospend", body)
    assert reply.status == 200 and reply.json() == {"new": True}
    history = tag_world.post("/api/tags/history", {"kind": "address_tag", "subject": STRANGER}).json()
    assert [c["origin"] for c in history["changes"]] == ["suggestion"]
    # now recorded, it is no longer suggested, and accepting again is refused
    assert (
        tag_world.post("/api/graph/tx", {"txid": h(1), "blockhash": h(490)}).json()["cospend"]["suggestions"]
        == []
    )
    again = tag_world.post("/api/tags/cospend", body)
    assert again.status == 422 and again.json() == {
        "error": "that address isn't suggested for this transaction"
    }


def test_an_address_not_suggested_is_refused_by_the_api_t504(
    tag_world: TagWorld, chain: FakeChain, conn: sqlite3.Connection
) -> None:
    chain.txs[(h(1), h(490))] = cospent(1)
    tags.set_mixing(conn, h(1), True, at="2026-11-29T12:00:00+00:00")  # flagged: nothing is suggested
    body = {
        "txid": h(1),
        "blockhash": h(490),
        "script": STRANGER,
        "entity_id": ME,
        "tax_account_id": wallet_of(conn),
    }
    reply = tag_world.post("/api/tags/cospend", body)
    assert reply.status == 422 and reply.json() == {
        "error": "that address isn't suggested for this transaction"
    }
    assert [a.script_hex for a in ac.addresses(conn)] == [MINE]


def test_a_suggestion_overtaken_by_an_edit_is_refused_by_the_api_with_a_fixed_message_t504(
    tag_world: TagWorld, chain: FakeChain, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain.txs[(h(1), h(490))] = cospent(1)
    wallet = wallet_of(conn)
    real = Graph.tx

    def then_flagged(self: Graph, txid: str, blockhash: str | None) -> Any:
        view = real(self, txid, blockhash)
        tags.set_mixing(conn, txid, True, at="2026-11-29T12:00:00+00:00")  # another tab, meanwhile
        return view

    monkeypatch.setattr(Graph, "tx", then_flagged)
    body = {"txid": h(1), "blockhash": h(490), "script": STRANGER, "entity_id": ME, "tax_account_id": wallet}
    reply = tag_world.post("/api/tags/cospend", body)
    assert reply.status == 422
    assert reply.json() == {"error": "what that suggestion rested on changed since: reload the transaction"}
    assert [a.script_hex for a in ac.addresses(conn)] == [MINE]


def test_an_unconfirmed_transaction_suggests_nothing_through_the_api_t506(
    world: World, chain: FakeChain, conn: sqlite3.Connection
) -> None:
    pending = dataclasses.replace(cospent(1), blockhash=None, confirmations=0, block_time=None)
    chain.txs[(h(1), None)] = pending
    assert world.post("/api/graph/tx", {"txid": h(1)}).json()["cospend"] == {
        "withheld": "unconfirmed",
        "candidates": [{"entity_id": ME, "tax_account_ids": [wallet_of(conn)]}],
        "suggestions": [],
    }


def test_a_transaction_waiting_for_review_after_a_reorg_suggests_nothing_through_the_api_t506(
    world: World, chain: FakeChain, conn: sqlite3.Connection
) -> None:
    # mined again since the reorg, but its review comes first: the route offers nothing to accept
    chain.txs[(h(1), h(490))] = cospent(1)
    conn.execute("INSERT INTO review_queue (txid) VALUES (?)", (h(1),))
    body = world.post("/api/graph/tx", {"txid": h(1), "blockhash": h(490)}).json()
    assert body["cospend"]["withheld"] == "queued_for_review" and body["cospend"]["suggestions"] == []


# --- Remembered rejections (ADR 0047) ---------------------------------------------------------------


def _reject(tag_world: TagWorld, entity_id: int = ME) -> Reply:
    return tag_world.post(
        "/api/tags/cospend/reject",
        {"txid": h(1), "blockhash": h(490), "script": STRANGER, "entity_id": entity_id},
    )


@pytest.mark.parametrize(
    "path", ["/api/tags/cospend/reject", "/api/tags/rejections/withdraw", "/api/tags/rejections"]
)
def test_the_rejection_routes_need_the_session(tag_world: TagWorld, path: str) -> None:
    assert call(tag_world.app, "POST", path, json_body={}).status == 401


def test_a_rejection_is_remembered_shown_with_its_undo_and_withdrawn_adr0047(
    tag_world: TagWorld, chain: FakeChain, conn: sqlite3.Connection
) -> None:
    chain.txs[(h(1), h(490))] = cospent(1)
    reply = _reject(tag_world)
    assert reply.status == 200, reply.body
    rid = reply.json()["id"]
    (s,) = tag_world.post("/api/graph/tx", {"txid": h(1), "blockhash": h(490)}).json()["cospend"][
        "suggestions"
    ]
    assert (s["rejected"], s["all_rejected"]) == ([{"entity_id": ME, "rejection_id": rid}], True)
    # the same address co-spent in another transaction: the same answer holds there
    chain.txs[(h(3), h(490))] = cospent(3)
    (t,) = tag_world.post("/api/graph/tx", {"txid": h(3), "blockhash": h(490)}).json()["cospend"][
        "suggestions"
    ]
    assert t["rejected"] == [{"entity_id": ME, "rejection_id": rid}]
    listed = tag_world.post("/api/tags/rejections", {}).json()
    assert listed == {
        "rejections": [
            {
                "id": rid,
                "kind": "cospend",
                "script": STRANGER,
                "entity_id": ME,
                "source_txid": h(1),
                "rejected_at": "2026-11-29T12:00:00+00:00",
            }
        ],
        "next": None,
    }
    again = _reject(tag_world)
    assert (again.status, again.json()) == (422, {"error": tags.HOLDS})
    accepted = tag_world.post(
        "/api/tags/cospend",
        {
            "txid": h(1),
            "blockhash": h(490),
            "script": STRANGER,
            "entity_id": ME,
            "tax_account_id": wallet_of(conn),
        },
    )
    assert (accepted.status, accepted.json()) == (422, {"error": tags.REJECTED})
    assert tag_world.post("/api/tags/rejections/withdraw", {"id": rid}).json() == {"id": rid}
    (s,) = tag_world.post("/api/graph/tx", {"txid": h(1), "blockhash": h(490)}).json()["cospend"][
        "suggestions"
    ]
    assert (s["rejected"], s["all_rejected"]) == ([], False)
    assert tag_world.post("/api/tags/rejections", {}).json() == {"rejections": [], "next": None}
    twice = tag_world.post("/api/tags/rejections/withdraw", {"id": rid})
    assert (twice.status, twice.json()) == (422, {"error": tags.NOT_HOLDING})
    # the address's history keeps both, as the user's
    history = tag_world.post("/api/tags/history", {"kind": "address_tag", "subject": STRANGER}).json()
    assert [(c["kind"], c["origin"]) for c in history["changes"]] == [
        ("suggestion_rejection", "user"),
        ("suggestion_rejection", "user"),
    ]


def test_only_a_candidate_the_heuristic_suggests_now_can_be_rejected_adr0047(
    tag_world: TagWorld, chain: FakeChain, conn: sqlite3.Connection
) -> None:
    chain.txs[(h(1), h(490))] = cospent(1)
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    refused = _reject(tag_world, exchange)  # not among this transaction's owners
    assert (refused.status, refused.json()) == (
        422,
        {"error": "that owner isn't one this address was co-spent with"},
    )
    tags.set_mixing(conn, h(1), True, at="2026-11-29T12:00:00+00:00")  # withheld: nothing is suggested
    withheld = _reject(tag_world)
    assert (withheld.status, withheld.json()) == (
        422,
        {"error": "that address isn't suggested for this transaction"},
    )
    assert tag_world.post("/api/tags/rejections", {}).json()["rejections"] == []


def test_a_rejection_overtaken_by_an_edit_is_refused_t504(
    tag_world: TagWorld, chain: FakeChain, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain.txs[(h(1), h(490))] = cospent(1)
    real = Graph.tx

    def then_flagged(self: Graph, txid: str, blockhash: str | None) -> Any:
        view = real(self, txid, blockhash)
        tags.set_mixing(conn, txid, True, at="2026-11-29T12:00:00+00:00")  # another tab, meanwhile
        return view

    monkeypatch.setattr(Graph, "tx", then_flagged)
    reply = _reject(tag_world)
    assert (reply.status, reply.json()) == (
        422,
        {"error": "what that suggestion rested on changed since: reload the transaction"},
    )
    assert conn.execute("SELECT count(*) FROM suggestion_rejection").fetchone() == (0,)


def test_the_list_of_rejections_is_paged_by_id_t205(
    tag_world: TagWorld, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tag_service, "REJECTIONS_PAGE", 2)
    for n in range(1, 4):
        conn.execute(
            "INSERT INTO suggestion_rejection (kind, script_hex, entity_id, source_txid, rejected_at)"
            " VALUES ('cospend', ?, 1, ?, '2026-11-29T12:00:00+00:00')",
            (f"0014{n:040x}", h(n)),
        )
    first = tag_world.post("/api/tags/rejections", {}).json()
    assert [r["id"] for r in first["rejections"]] == [1, 2] and first["next"] == 2
    second = tag_world.post("/api/tags/rejections", {"after": first["next"]}).json()
    assert [r["id"] for r in second["rejections"]] == [3] and second["next"] is None


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/tags/cospend/reject", {"txid": "zz", "script": STRANGER, "entity_id": 1}),
        ("/api/tags/cospend/reject", {"txid": "ab" * 32, "script": "XY", "entity_id": 1}),
        ("/api/tags/cospend/reject", {"txid": "ab" * 32, "script": STRANGER, "entity_id": 0}),
        ("/api/tags/cospend/reject", {"txid": "ab" * 32, "script": STRANGER, "entity_id": 1, "account": 2}),
        ("/api/tags/rejections/withdraw", {"id": 0}),
        ("/api/tags/rejections/withdraw", {"id": "1"}),
        ("/api/tags/rejections", {"after": -1}),
    ],
)
def test_a_malformed_rejection_request_is_a_422(tag_world: TagWorld, path: str, body: dict[str, Any]) -> None:
    reply = tag_world.post(path, body)
    assert (reply.status, reply.json()) == (
        422,
        {"error": "invalid request"},
    )  # the input never echoed (T-403)
