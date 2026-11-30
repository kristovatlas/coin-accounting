"""The doxx override routes and the sell planner's override fields (ADR 0010: manual overrides
persist; T-408, T-505, T-511)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from coinacct.api.app import create_app
from coinacct.api.session import Sessions
from coinacct.services.imports import Imports
from coinacct.services.startup import NodeStatus
from coinacct.services.tags import Tagging
from coinacct.storage import tags
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_reader
from tests.unit.services.test_doxx import World, build, h

from .asgi import PORT, Reply, call

TOKEN = "launch-token-for-tests"
AT = "2026-11-29T12:00:00+00:00"


class App:
    def __init__(self, tmp_path: Path) -> None:
        d = tmp_path / "data"
        d.mkdir(mode=0o700)
        data = open_data_dir(str(d))
        self.w: World = build(data)
        imports = Imports(self.w.conn, lambda: open_reader(data), None)
        self.app = create_app(
            port=PORT,
            sessions=Sessions(TOKEN),
            status=lambda: NodeStatus(online=False, chain="regtest", reasons=()),
            on_quit=lambda: None,
            tagging=Tagging(self.w.conn, lambda: open_reader(data), imports, now=lambda: AT),
            planner=self.w.planner,
        )
        session = call(self.app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
        self.auth = {"Authorization": f"Bearer {session}"}

    def post(self, path: str, body: dict[str, Any]) -> Reply:
        return call(self.app, "POST", path, headers=self.auth, json_body=body)

    def plan(self) -> dict[str, Any]:
        body: dict[str, Any] = call(self.app, "GET", "/api/sell-planner", headers=self.auth).json()
        return body


@pytest.fixture
def app(tmp_path: Path) -> Iterator[App]:
    a = App(tmp_path)
    yield a
    a.w.conn.close()


def _coin(plan: dict[str, Any], txid: str, vout: int) -> dict[str, Any]:
    (found,) = [
        {**u, "set": g["entities"]}
        for g in plan["groups"]
        for u in g["utxos"]
        if (u["txid"], u["vout"]) == (txid, vout)
    ]
    return found


@pytest.mark.parametrize("path", ["/api/tags/doxx-override", "/api/tags/doxx-override/withdraw"])
def test_the_override_routes_need_the_session(app: App, path: str) -> None:
    assert call(app.app, "POST", path, json_body={}).status == 401


def test_an_added_link_shows_in_the_plan_and_its_withdrawal_takes_it_off(app: App) -> None:
    x = app.w.exchange
    reply = app.post("/api/tags/doxx-override", {"txid": h(10), "vout": 0, "entity_id": x, "present": True})
    assert reply.status == 200
    new = reply.json()["id"]
    plan = app.plan()
    coin = _coin(plan, h(10), 0)
    assert coin["set"] == [x]
    assert coin["links"] == [
        {
            "entity": x,
            "confidence": "certain",
            "reason": "manual",
            "txid": None,
            "source": None,
            "heuristic": False,
        }
    ]
    assert plan["overrides"] == [
        {"id": new, "txid": h(10), "vout": 0, "entity": x, "present": True, "made_at": AT}
    ]
    assert [c.origin for c in tags.changes(app.w.conn, ("override", f"{h(10)}:0"))] == ["user"]
    assert app.post("/api/tags/doxx-override/withdraw", {"id": new}).json() == {"id": new}
    plan = app.plan()
    assert (_coin(plan, h(10), 0)["set"], plan["overrides"]) == ([], [])


def test_a_removed_link_is_listed_as_suppressed_t511(app: App) -> None:
    x = app.w.exchange
    app.post("/api/tags/doxx-override", {"txid": h(1), "vout": 0, "entity_id": x, "present": False})
    plan = app.plan()
    assert x not in _coin(plan, h(2), 1)["set"]
    gone = [s for s in plan["suppressed"] if (s["txid"], s["vout"], s["link"]["entity"]) == (h(2), 1, x)]
    assert gone and gone[0]["link"]["confidence"] == "certain" and gone[0]["link"]["reason"] == "change_of"
    # each entry names the coin the link was kept off, never the link's own transaction or source
    removed = [s["link"] for s in plan["suppressed"] if (s["txid"], s["vout"]) == (h(1), 0)]
    assert [r["reason"] for r in removed] == ["received_from"]
    reused = [s for s in plan["suppressed"] if s["link"]["reason"] == "address_reuse"]
    assert reused and all(s["txid"] != s["link"]["source"]["txid"] for s in reused)


def test_an_override_outside_the_graph_is_unresolved_as_an_override(app: App) -> None:
    x = app.w.exchange
    app.post("/api/tags/doxx-override", {"txid": h(999), "vout": 0, "entity_id": x, "present": True})
    assert {"txid": h(999), "vout": 0, "entity": x, "why": "not_owned", "kind": "override"} in app.plan()[
        "unresolved"
    ]


def test_refusals_are_fixed_and_store_nothing_t403(app: App) -> None:
    stranger, x = app.w.stranger, app.w.exchange
    reply = app.post(
        "/api/tags/doxx-override", {"txid": h(10), "vout": 0, "entity_id": stranger, "present": True}
    )
    assert (reply.status, reply.json()) == (
        422,
        {"error": "that owner can't link coins to you: only one that knows your identity can"},
    )
    app.post("/api/tags/doxx-override", {"txid": h(10), "vout": 0, "entity_id": x, "present": True})
    again = app.post("/api/tags/doxx-override", {"txid": h(10), "vout": 0, "entity_id": x, "present": True})
    assert (again.status, again.json()) == (
        422,
        {"error": "that coin already has that answer for that owner"},
    )
    gone = app.post("/api/tags/doxx-override/withdraw", {"id": 999})
    assert (gone.status, gone.json()) == (422, {"error": "that override no longer holds: reload"})
    assert len(app.plan()["overrides"]) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"txid": "AB" * 32, "vout": 0, "entity_id": 2, "present": True},
        {"txid": "ab" * 32, "vout": -1, "entity_id": 2, "present": True},
        {"txid": "ab" * 32, "vout": 2**32, "entity_id": 2, "present": True},
        {"txid": "ab" * 32, "vout": "0", "entity_id": 2, "present": True},
        {"txid": "ab" * 32, "vout": 0, "entity_id": 2, "present": "yes"},
        {"txid": "ab" * 32, "vout": 0, "entity_id": 2, "present": 1},
        {"txid": "ab" * 32, "vout": 0, "entity_id": 2},
        {"txid": "ab" * 32, "vout": 0, "entity_id": 2, "present": True, "extra": 1},
    ],
)
def test_a_malformed_body_is_a_422_without_the_input(app: App, body: dict[str, Any]) -> None:
    reply = app.post("/api/tags/doxx-override", body)
    assert (reply.status, reply.json()) == (422, {"error": "invalid request"})
