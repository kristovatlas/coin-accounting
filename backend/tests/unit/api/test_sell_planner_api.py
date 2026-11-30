"""The sell-planner route (PLAN §5, M4; ADR 0010; T-504, T-505, T-511), through `services.doxx.Planner`.
Synthetic data only: the story is `unit/services/test_doxx.py`'s."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from coinacct.api.app import create_app
from coinacct.api.security import ASGIApp
from coinacct.api.session import Sessions
from coinacct.doxx import engine
from coinacct.services.doxx import Planner
from coinacct.services.startup import NodeStatus
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import DataDir, open_data_dir
from coinacct.storage.db import DbBusy, open_db, open_reader
from tests.unit.services.test_doxx import MINE, TIP, build, cover, damage_cached_tx, equal_payment, h

from .asgi import PORT, Reply, call

TOKEN = "launch-token-for-tests"
PATH = "/api/sell-planner"


def app_with(planner: Planner) -> tuple[ASGIApp, dict[str, str]]:
    app = create_app(
        port=PORT,
        sessions=Sessions(TOKEN),
        status=lambda: NodeStatus(online=False, chain="regtest", reasons=()),
        on_quit=lambda: None,
        planner=planner,
    )
    session = call(app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
    return app, {"Authorization": f"Bearer {session}"}


@pytest.fixture
def data(tmp_path: Path) -> DataDir:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    return open_data_dir(str(d))


def plan_of(data: DataDir) -> tuple[Reply, dict[str, int]]:
    w = build(data)
    try:
        app, auth = app_with(w.planner)
        ids = {"x": w.exchange, "e": w.employer, "y": w.stranger, "unmatched": w.unmatched}
        return call(app, "GET", PATH, headers=auth), ids
    finally:
        w.conn.close()


def coins(body: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    return {(u["txid"], u["vout"]): {**u, "set": g["entities"]} for g in body["groups"] for u in g["utxos"]}


def test_without_a_session_it_is_a_401(data: DataDir) -> None:
    app, _ = app_with(Planner(lambda: open_reader(data)))
    reply = call(app, "GET", PATH)
    assert reply.status == 401 and reply.json() == {"error": "not authenticated"}


def test_the_coins_come_grouped_by_doxx_set_with_each_links_certainty(data: DataDir) -> None:
    reply, ids = plan_of(data)
    assert reply.status == 200
    body = reply.json()
    both = sorted((ids["x"], ids["e"]))
    assert [g["entities"] for g in body["groups"]] == [[], both]  # multi-valued sets
    assert body["groups"][1]["sats"] == 40_000
    by = coins(body)
    change = by[(h(2), 1)]
    assert {(link["entity"], link["confidence"], link["reason"]) for link in change["links"]} == {
        (ids["x"], "certain", "change_of"),
        (ids["e"], "certain", "change_of"),
    }
    assert {"txid": h(1), "vout": 0} in [link["source"] for link in change["links"]]
    assert change["set"] == both and change["sats"] == 10_000 and change["height"] == 110
    clustered = by[(h(5), 1)]["links"]
    assert [(link["confidence"], link["reason"], link["txid"], link["heuristic"]) for link in clustered] == [
        ("inferred", "cluster_backward", h(6), True)
    ] * 2  # the co-spend, from a coin at the doxxed address (T-504)
    mixed = by[(h(7), 1)]["links"]  # through the transaction flagged mixing
    assert {(link["confidence"], link["txid"], link["heuristic"]) for link in mixed} == {
        ("inferred", h(7), False)
    }
    assert by[(h(10), 0)]["links"] == [] and by[(h(10), 0)]["set"] == []
    names = {e["id"]: e["name"] for e in body["entities"]}
    assert names == {ids["x"]: "Exchange X", ids["e"]: "Employer E", ids["y"]: "Exchange Y"}
    assert body["as_of"] == {"blockhash": TIP.blockhash, "height": TIP.height}


def test_suggestions_unresolved_and_what_is_missing_come_too(data: DataDir) -> None:
    reply, ids = plan_of(data)
    body = reply.json()
    assert body["suggestions"] == [{"txid": h(11), "vout": 0, "entity": ids["x"], "from_txid": h(11)}]
    assert body["unresolved"] == [
        {"txid": h(13), "vout": 0, "entity": ids["y"], "why": "not_identity", "kind": "received"}
    ]
    assert (body["overrides"], body["suppressed"]) == ([], [])
    assert body["uncached"] == [h(1), h(3), h(5), h(10), h(13)]
    assert body["unmatched_events"] == [ids["unmatched"]]
    assert body["partial"] == [] and body["withdrawals_without_txid"] == []
    assert body["detected_mixes"] == []
    assert body["incomplete"] == sorted(MINE.values())  # nothing scanned in this story (T-511)
    assert (body["complete"], body["catching_up"]) == (False, False)
    assert body["not_yet"] == [{"field": "basis", "issue": 293}, {"field": "holding_period", "issue": 293}]


def test_with_nothing_imported_the_reply_is_empty(data: DataDir) -> None:
    conn = open_db(data)
    record_chain(conn, "regtest")
    conn.close()
    app, auth = app_with(Planner(lambda: open_reader(data)))
    body = call(app, "GET", PATH, headers=auth).json()
    assert body["groups"] == [] and body["entities"] == [] and body["suggestions"] == []
    assert (body["as_of"], body["catching_up"], body["uncached"]) == (None, False, [])
    assert (body["complete"], body["incomplete"], body["partial"]) == (False, [], [])
    assert (body["unmatched_events"], body["withdrawals_without_txid"]) == ([], [])
    assert [n["field"] for n in body["not_yet"]] == ["basis", "holding_period"]


def test_a_busy_db_is_a_503(data: DataDir) -> None:
    def busy() -> sqlite3.Connection:
        raise DbBusy("the user DB is busy; try again in a moment")

    app, auth = app_with(Planner(busy))
    reply = call(app, "GET", PATH, headers=auth)
    assert reply.status == 503 and "busy" in reply.json()["error"]


def test_an_engine_refusal_is_a_fixed_422_without_chain_data_t403(
    data: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> engine.Doxx:
        raise engine.DoxxError(f"coin {h(2)}:1: its address differs")

    monkeypatch.setattr(engine, "doxx", refuse)
    reply, _ = plan_of(data)
    assert reply.status == 422
    assert reply.json() == {"error": "the cached chain data doesn't form one history; sync again"}


def test_a_fully_scanned_plan_is_complete(data: DataDir) -> None:
    w = build(data)
    try:
        cover(w.conn)
        app, auth = app_with(w.planner)
        body = call(app, "GET", PATH, headers=auth).json()
    finally:
        w.conn.close()
    assert (body["complete"], body["incomplete"]) == (True, [])
    assert {u["complete"] for g in body["groups"] for u in g["utxos"]} == {True}


def test_a_damaged_cache_is_a_fixed_422_without_chain_data_t403(data: DataDir) -> None:
    w = build(data)
    try:
        damage_cached_tx(w.conn, h(6))
        app, auth = app_with(w.planner)
        reply = call(app, "GET", PATH, headers=auth)
    finally:
        w.conn.close()
    assert reply.status == 422
    assert reply.json() == {"error": "the user DB can't be used right now; see the log"}


def test_without_the_service_there_is_no_route(data: DataDir) -> None:
    app = create_app(
        port=PORT,
        sessions=Sessions(TOKEN),
        status=lambda: NodeStatus(online=False, chain="regtest", reasons=()),
        on_quit=lambda: None,
    )
    session = call(app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
    assert call(app, "GET", PATH, headers={"Authorization": f"Bearer {session}"}).status == 404


def test_a_transaction_that_looks_like_a_coinjoin_is_listed_t504(data: DataDir) -> None:
    w = equal_payment(data)
    try:
        app, auth = app_with(w.planner)
        body = call(app, "GET", PATH, headers=auth).json()
    finally:
        w.conn.close()
    assert body["detected_mixes"] == [h(2)]
    links = coins(body)[(h(2), 1)]["links"]
    assert {link["confidence"] for link in links if link["entity"] == w.exchange} == {
        "certain"
    }  # suggested only
