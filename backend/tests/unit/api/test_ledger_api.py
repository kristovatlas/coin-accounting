"""The ledger route (PLAN §7, ADR 0021 §1; M6): the lot engine's run of the stored events, through
`services.ledger.Ledger`. Synthetic data only."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from coinacct.api.app import _blocking, _stopped, _usd, create_app
from coinacct.api.session import Sessions
from coinacct.chain.mempool import MempoolView, PendingActivity
from coinacct.domain.chain import Outpoint, Tx, TxIn, TxOut
from coinacct.services.events import Events
from coinacct.services.jobs import LastMempool
from coinacct.services.ledger import Ledger, Unchecked, UncheckedCoin, Untraced
from coinacct.services.startup import NodeStatus
from coinacct.storage import accounts as ac
from coinacct.storage import chain_cache, tracing
from coinacct.storage.chain_state import Tip, record_chain, set_tip
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import DbBusy, open_db, open_reader
from coinacct.tax import engine
from tests.unit.services.test_ledger import cover

from .asgi import PORT, Reply, call

TOKEN = "launch-token-for-tests"
NOW = "2026-10-14T12:00:00+00:00"


class World:
    def __init__(self, tmp_path: Path) -> None:
        d = tmp_path / "data"
        d.mkdir(mode=0o700)
        data = open_data_dir(str(d))
        self.db = open_db(data)
        record_chain(self.db, "regtest")
        self.wallet = ac.add_tax_account(self.db, "Wallet", "self_custody")  # automatic, the default
        self.manual = ac.add_tax_account(self.db, "Manual wallet", "self_custody", automatic=False)
        for wallet in (self.wallet, self.manual):  # tracked from the start: the tests' spends block apart
            tracing.set_tracking_start(self.db, wallet, datetime(2020, 1, 1, tzinfo=UTC), at=NOW)
        exchange = ac.add_entity(self.db, "Some exchange", "exchange")
        self.exchange = ac.add_tax_account(self.db, "Exchange", "custodial", entity_id=exchange)
        reader = lambda: open_reader(data)  # noqa: E731 - one opener for both services
        self.mempool = LastMempool()  # the chain jobs' last pass: none until a test sets one
        self.app = create_app(
            port=PORT,
            sessions=Sessions(TOKEN),
            status=lambda: NodeStatus(online=False, chain="regtest", reasons=()),
            on_quit=lambda: None,
            events=Events(self.db, reader, now=lambda: NOW),
            ledger=Ledger(reader, self.mempool.get),
        )
        session = call(self.app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
        self.auth = {"Authorization": f"Bearer {session}"}

    def add(self, kind: str, account: int, at: str, sats: int, **kw: Any) -> int:
        reply = call(
            self.app,
            "POST",
            "/api/events",
            headers=self.auth,
            json_body={"kind": kind, "account": account, "at": at, "sats": sats, **kw},
        )
        assert reply.status == 201, reply.body
        event_id: int = reply.json()["id"]
        return event_id

    def identify(self, event_id: int, *choices: tuple[int | str, int]) -> None:
        body = {"id": event_id, "choices": [{"lot": str(lot), "sats": sats} for lot, sats in choices]}
        assert call(self.app, "POST", "/api/events/identify", headers=self.auth, json_body=body).status == 200

    def ledger(self) -> Reply:
        return call(self.app, "GET", "/api/ledger", headers=self.auth)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = World(tmp_path)
    yield w
    w.db.close()


def test_the_ledger_needs_a_session_t104(world: World) -> None:
    assert call(world.app, "GET", "/api/ledger").status == 401


def test_automatic_mode_shows_the_lots_it_used_adr0021(world: World) -> None:
    a = world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    b = world.add("buy", world.wallet, "2024-02-02T12:00:00Z", 1_000, usd="20.00")
    spend = world.add("spend", world.wallet, "2025-03-01T12:00:00Z", 1_000, usd="60.00")
    reply = world.ledger()
    assert reply.status == 200
    out = reply.json()
    assert out["allocations"] == [
        {
            "event": spend,
            "lot": str(a),
            "sats": 1_000,
            "basis": "10.00",
            "proceeds": "60.00",
            "acquired": "2024-01-02",
            "disposed": "2025-03-01",
            "long_term": True,
            "rule": "cost",
            "lot_basis": None,
            "lot_loss_basis": None,
            "inherited": False,
            "bought": True,  # a buy in the spending account itself
            "carried_fee": 0,
            "carried_from": [],
        }
    ]
    assert out["holdings"] == [
        {
            "lot": str(b),
            "account": world.wallet,
            "acquired": "2024-02-02",
            "sats": 1_000,
            "basis": "20.00",
            "loss_basis": None,
            "loss_from": None,
            "always_long": False,
            "unknown_basis": False,
        }
    ]
    assert out["created"] == []
    assert (out["automatic"], out["stale"], out["traced"], out["late"], out["replay_stopped"]) == (
        [],
        [],
        [],
        [],
        None,
    )
    # the spend names no transaction the chain cache holds, so the wallet's figures are FIFO's,
    # provisionally, and block (ADR 0041)
    assert out["blocking"] == [{"kind": "untraced", "event": spend, "reason": "no_txid"}]


def test_a_late_choice_comes_with_the_standing_methods_figures_adr0008(world: World) -> None:
    a = world.add("buy", world.manual, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    b = world.add("buy", world.manual, "2024-02-02T12:00:00Z", 1_000, usd="20.00")
    spend = world.add("spend", world.manual, "2025-03-01T12:00:00Z", 1_000, usd="60.00")
    world.identify(spend, (b, 1_000))  # now, after the spend: late, and not what FIFO would use
    out = world.ledger().json()
    assert [(r["event"], r["lot"]) for r in out["allocations"]] == [(spend, str(b))]  # the choice is used
    (late,) = out["late"]
    assert (late["event"], late["identified_at"], late["replayed"]) == (spend, NOW, True)
    assert [(p["event"], p["lot"], p["basis"]) for p in late["standing"]] == [(spend, str(a), "10.00")]


def test_moves_gifts_and_what_blocks_a_report(world: World) -> None:
    a = world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    deposit = world.add("deposit", world.wallet, "2024-03-02T12:00:00Z", 600, to=world.exchange, fee_sats=100)
    gift = world.add("gift_out", world.wallet, "2024-04-02T12:00:00Z", 400, usd="0.00")
    short = world.add("sell", world.exchange, "2024-05-02T12:00:00Z", 900, usd="45.00")
    out = world.ledger().json()
    (move,) = out["moves"]
    assert (move["event"], move["lot"], move["into"], move["to"], move["sats"]) == (
        deposit,
        str(a),
        f"{a}@{deposit}",
        world.exchange,
        500,
    )
    assert [
        (g["event"], g["lot"], g["sats"], g["unknown_basis"], g["always_long"]) for g in out["gifts"]
    ] == [(gift, str(a), 400, False, False)]
    assert (move["carried_fee"], move["carried_from"]) == (100, [])  # the fee's basis rides on (ADR 0043)
    assert out["blocking"] == [
        {"kind": "missing_lots", "event": short, "sats": 400, "proceeds": "20.00"},
        {"kind": "untraced", "event": deposit, "reason": "no_txid"},  # no txid: provisional
        {"kind": "untraced", "event": gift, "reason": "no_txid"},
    ]


def test_a_sales_rows_say_whether_each_lot_was_inherited_or_bought_there(world: World) -> None:
    """The reports read both flags (Form 8949's INHERITED date, and the covered box, ADR 0011), so the
    ledger sends them: an inherited lot, then a lot bought in the selling account itself."""
    inherited = world.add("inherit", world.exchange, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    bought = world.add("buy", world.exchange, "2025-02-02T12:00:00Z", 1_000, usd="20.00")
    sale = world.add("sell", world.exchange, "2025-06-02T12:00:00Z", 2_000, usd="90.00")
    rows = world.ledger().json()["allocations"]
    assert [(r["event"], r["lot"], r["inherited"], r["bought"]) for r in rows] == [
        (sale, str(inherited), True, False),
        (sale, str(bought), False, True),
    ]
    assert {(r["carried_fee"], tuple(r["carried_from"])) for r in rows} == {(0, ())}


def test_an_automatic_accounts_stored_choice_is_listed_unused(world: World) -> None:
    a = world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    b = world.add("buy", world.wallet, "2024-02-02T12:00:00Z", 1_000, usd="20.00")
    spend = world.add("spend", world.wallet, "2025-03-01T12:00:00Z", 1_000, usd="60.00")
    world.identify(spend, (b, 1_000))
    out = world.ledger().json()
    assert (out["automatic"], out["stale"], out["late"]) == ([spend], [], [])
    assert [r["lot"] for r in out["allocations"]] == [str(a)]  # FIFO's oldest, not the stored choice


def test_a_damaged_stored_event_is_a_422_with_the_remedy_t408(world: World) -> None:
    world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    world.db.execute("UPDATE event SET usd = '1.001'")  # damage that bypasses the module
    reply = world.ledger()
    assert reply.status == 422
    assert reply.json() == {"error": "a stored event is damaged (T-408): restore the user DB from a backup"}


@pytest.mark.parametrize(("amount", "text"), [("1E+2", "100"), ("0.10", "0.10"), ("-5.00", "-5.00")])
def test_money_is_written_without_an_exponent(amount: str, text: str) -> None:
    assert _usd(Decimal(amount)) == text


def test_an_engine_refusal_is_a_422_naming_only_the_event_t403(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine's own text can repeat stored lot ids and account names; the reply names only the
    event. The engine is made to refuse: stored events that would make it refuse are refused by
    storage first, and self-transfers now block instead (ADR 0041)."""
    world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")

    def refuse(*args: object, **kwargs: object) -> engine.Result:
        raise engine.EngineError("event '7': lot 'Cold wallet secret label' can't be used")

    monkeypatch.setattr(engine, "run", refuse)
    reply = world.ledger()
    assert reply.status == 422
    assert reply.json() == {
        "error": "the lot engine can't use event 7 as stored: check it, its accounts and its lots"
    }


def test_a_self_transfer_blocks_as_untraced_naming_only_the_event_adr0041(world: World) -> None:
    """A self-transfer whose transaction the chain cache doesn't hold leaves its wallet out of coin
    tracing (`no_transaction`), so the engine blocks it as a self-transfer from an account that isn't
    coin-traced, figuring it by FIFO meanwhile; the wallet it arrives in has no tracking start, which
    blocks too. The reply gives the event or account and the reason, not the engine's detail."""
    world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    cold = ac.add_tax_account(world.db, "Cold wallet", "self_custody")
    move = world.add("self_transfer", world.wallet, "2024-03-02T12:00:00Z", 1_000, to=cold)
    reply = world.ledger()
    assert reply.status == 200
    assert reply.json()["blocking"] == [
        {"kind": "untraced", "account": cold, "reason": "no_tracking_start"},
        {"kind": "untraced", "event": move, "reason": "mixed_transfer"},
        {"kind": "untraced", "event": move, "reason": "no_txid"},
    ]
    assert "coin-traced" not in reply.body.decode()  # nothing of the engine's detail text


def test_two_spends_naming_one_transaction_block_naming_each_event_adr0041(world: World) -> None:
    """Two leaving events naming one cached transaction block, each named with the ledger's fixed reason
    (`shared_transaction`, ADR 0041 §3), and the ledger still answers, by FIFO, provisionally."""
    script = "0014" + "11" * 20  # synthetic
    ac.add_addresses(world.db, [(script, None)], entity_id=1, tax_account_id=world.wallet, source="manual")
    tip = Tip(f"{200:064x}", 200)
    set_tip(world.db, tip)
    cover(world.db)
    tx = Tx(
        f"{2:064x}",
        f"{150:064x}",
        51,
        int(datetime(2025, 3, 1, 12, tzinfo=UTC).timestamp()),
        (TxIn(Outpoint(f"{1:064x}", 0), 0xFFFFFFFD, TxOut(1_000, script, "witness_v0_keyhash")),),
        (TxOut(990, "0014" + "33" * 20, "witness_v0_keyhash"),),
    )
    chain_cache.put_tx(world.db, tx, 150, tip)
    chain_cache.put_position(world.db, tx.txid, tx.blockhash or "", 1, tip)  # as a sync records it
    world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    first = world.add("spend", world.wallet, "2025-03-01T12:00:00Z", 500, usd="30.00", txid=tx.txid)
    second = world.add("spend", world.wallet, "2025-03-01T12:00:00Z", 490, usd="30.00", txid=tx.txid)
    reply = world.ledger()
    assert reply.status == 200
    assert reply.json()["blocking"] == [
        {"kind": "untraced", "event": first, "reason": "shared_transaction"},
        {"kind": "untraced", "event": second, "reason": "shared_transaction"},
    ]


def test_a_gift_without_its_donors_basis_blocks_a_report(world: World) -> None:
    gift = world.add(
        "gift_in", world.wallet, "2024-01-02T12:00:00Z", 1_000, fmv="10.00", donor_acquired="2020-01-01"
    )
    out = world.ledger().json()
    assert out["blocking"] == [{"kind": "unknown_basis", "lot": str(gift)}]
    (held,) = out["holdings"]
    assert (held["lot"], held["unknown_basis"]) == (str(gift), True)


def test_stale_choices_are_listed_apart_and_fall_back(world: World) -> None:
    """A deposit with no choice moves FIFO's oldest lot; two exchange sales chose the lot it would
    otherwise have moved, so both are stale at once, and each takes FIFO (the exchange is manual)."""
    exchange = ac.add_entity(world.db, "Another exchange", "exchange")
    x = ac.add_tax_account(world.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    a = world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    b = world.add("buy", world.wallet, "2024-02-02T12:00:00Z", 1_000, usd="20.00")
    deposit = world.add("deposit", world.wallet, "2024-03-02T12:00:00Z", 1_000, to=x)
    first = world.add("sell", x, "2025-03-01T12:00:00Z", 500, usd="30.00")
    second = world.add("sell", x, "2025-03-02T12:00:00Z", 500, usd="30.00")
    world.identify(first, (f"{b}@{deposit}", 500))
    world.identify(second, (f"{b}@{deposit}", 500))
    out = world.ledger().json()
    assert (out["automatic"], out["stale"]) == ([], [first, second])
    assert [r["lot"] for r in out["allocations"]] == [f"{a}@{deposit}"] * 2


def test_a_late_transfer_shows_the_parts_the_standing_method_would_move(world: World) -> None:
    exchange = ac.add_entity(world.db, "Another exchange", "exchange")
    x = ac.add_tax_account(world.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    a = world.add("buy", world.manual, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    b = world.add("buy", world.manual, "2024-02-02T12:00:00Z", 1_000, usd="20.00")
    deposit = world.add("deposit", world.manual, "2024-03-02T12:00:00Z", 1_000, to=x)
    world.identify(deposit, (b, 1_000))  # now: late, and not FIFO's
    (late,) = world.ledger().json()["late"]
    assert late["event"] == deposit
    assert [(p["event"], p["lot"], p["into"], p["to"]) for p in late["standing"]] == [
        (deposit, str(a), f"{a}@{deposit}", x)
    ]


def test_a_gifts_two_bases_are_shown_held_and_sold_at_a_loss(world: World) -> None:
    """The donor's basis (100.00) is above the FMV at the gift (50.00): a sale below both takes the loss
    basis, and its holding period from the gift (IRC §1015(a))."""
    gift = world.add(
        "gift_in",
        world.manual,
        "2024-01-02T12:00:00Z",
        1_000,
        usd="100.00",
        fmv="50.00",
        donor_acquired="2020-01-01",
    )
    (held,) = world.ledger().json()["holdings"]
    assert (held["acquired"], held["basis"], held["loss_basis"], held["loss_from"]) == (
        "2020-01-01",
        "100.00",
        "50.00",
        "2024-01-02",
    )
    sale = world.add("sell", world.manual, "2024-06-02T12:00:00Z", 1_000, usd="30.00")
    (row,) = world.ledger().json()["allocations"]
    assert (row["event"], row["lot"], row["rule"], row["basis"], row["acquired"], row["long_term"]) == (
        sale,
        str(gift),
        "fmv_at_gift",
        "50.00",
        "2024-01-02",
        False,
    )
    assert (row["lot_basis"], row["lot_loss_basis"]) == ("100.00", "50.00")


def test_a_gifted_inheritance_stays_long_term_and_an_unrecorded_withdrawal_makes_a_lot(world: World) -> None:
    inherited = world.add("inherit", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="40.00")
    gift = world.add("gift_out", world.wallet, "2024-02-02T12:00:00Z", 1_000, usd="0.00")
    out_ = world.add("withdrawal", world.exchange, "2024-03-02T12:00:00Z", 500, to=world.wallet)
    out = world.ledger().json()
    assert [(g["event"], g["lot"], g["always_long"]) for g in out["gifts"]] == [(gift, str(inherited), True)]
    (made,) = out["created"]
    assert (made["lot"].startswith(f"{out_}@"), made["account"], made["sats"], made["unknown_basis"]) == (
        True,
        world.exchange,
        500,
        True,
    )
    assert out["blocking"] == [
        {"kind": "unknown_basis", "lot": made["lot"]},
        {"kind": "untraced", "event": gift, "reason": "no_txid"},  # no txid: provisional
    ]


def test_a_withdrawals_missing_basis_in_an_account_with_lots_is_a_422_naming_it(world: World) -> None:
    """The withdrawal named a basis for sats its account held no lots for; an earlier deposit added
    later gives the account lots, so that basis can't apply, and the engine refuses that event."""
    world.add("buy", world.wallet, "2024-01-02T12:00:00Z", 1_000, usd="10.00")
    out_ = world.add(
        "withdrawal",
        world.exchange,
        "2024-03-02T12:00:00Z",
        500,
        to=world.wallet,
        missing_basis="7.00",
        missing_acquired="2023-01-01",
    )
    assert world.ledger().status == 200
    world.add("deposit", world.wallet, "2024-02-02T12:00:00Z", 1_000, to=world.exchange)
    reply = world.ledger()
    assert reply.status == 422
    assert reply.json() == {
        "error": f"the lot engine can't use event {out_} as stored: check it, its accounts and its lots"
    }


def test_a_busy_db_is_a_503(tmp_path: Path) -> None:
    def busy() -> Any:
        raise DbBusy("the user DB is busy; try again in a moment")

    app = create_app(
        port=PORT,
        sessions=Sessions(TOKEN),
        status=lambda: NodeStatus(online=False, chain=None, reasons=()),
        on_quit=lambda: None,
        ledger=Ledger(busy),
    )
    session = call(app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
    reply = call(app, "GET", "/api/ledger", headers={"Authorization": f"Bearer {session}"})
    assert reply.status == 503 and "busy" in reply.json()["error"]


def test_a_held_inheritance_is_always_long_and_a_late_gift_shows_the_standing_lots(world: World) -> None:
    inherited = world.add("inherit", world.manual, "2024-01-02T12:00:00Z", 1_000, usd="40.00")
    later = world.add("buy", world.manual, "2024-02-02T12:00:00Z", 1_000, usd="20.00")
    (first, second) = world.ledger().json()["holdings"]
    assert (first["lot"], first["always_long"], second["always_long"]) == (str(inherited), True, False)
    gift = world.add("gift_out", world.manual, "2024-03-02T12:00:00Z", 1_000, usd="0.00")
    world.identify(gift, (later, 1_000))  # now: late, and not FIFO's
    out = world.ledger().json()
    assert [(g["event"], g["lot"]) for g in out["gifts"]] == [(gift, str(later))]
    (late,) = out["late"]
    assert [(p["event"], p["lot"], p["always_long"], p["unknown_basis"]) for p in late["standing"]] == [
        (gift, str(inherited), True, False)
    ]


def test_a_replay_stopped_at_a_wallet_spend_names_its_stored_event_adr0040(world: World) -> None:
    """A late withdrawal choice puts the newer buy's lot on the wallet's coin, the replay (FIFO) both
    buys' lots; a spend of the coin to two identical outputs traces in the real run but blocks in the
    replay, which stops at the spend's wallet transaction. The reply names the stored spend (ADR 0040),
    never the engine's id for its wallet transaction (until #371's review, a 500)."""
    script, stranger = "0014" + "11" * 20, "0014" + "33" * 20  # synthetic
    ac.add_addresses(world.db, [(script, None)], entity_id=1, tax_account_id=world.wallet, source="manual")
    tip = Tip(f"{200:064x}", 200)
    set_tip(world.db, tip)
    cover(world.db)
    keyhash = "witness_v0_keyhash"
    bought = datetime(2024, 1, 2, 12, tzinfo=UTC)
    funding = Tx(
        f"{1:064x}",
        f"{100:064x}",
        101,
        int(bought.timestamp()),
        (TxIn(Outpoint(f"{99:064x}", 0), 0xFFFFFFFD, TxOut(5_000, stranger, keyhash)),),
        (TxOut(1_000, script, keyhash), TxOut(3_900, stranger, keyhash)),
    )
    spending = Tx(
        f"{2:064x}",
        f"{150:064x}",
        51,
        int(datetime(2025, 3, 1, 12, tzinfo=UTC).timestamp()),
        (TxIn(Outpoint(funding.txid, 0), 0xFFFFFFFD, TxOut(1_000, script, keyhash)),),
        (TxOut(500, stranger, keyhash), TxOut(500, stranger, keyhash)),
    )
    for cached, height in ((funding, 100), (spending, 150)):
        chain_cache.put_tx(world.db, cached, height, tip)
        chain_cache.put_position(
            world.db, cached.txid, cached.blockhash or "", 1, tip
        )  # as a sync records it
    exchange = ac.add_entity(world.db, "Another exchange", "exchange")
    x = ac.add_tax_account(world.db, "Manual exchange", "custodial", entity_id=exchange, automatic=False)
    world.add("buy", x, "2023-12-31T12:00:00Z", 500, usd="1.00")
    newer = world.add("buy", x, "2024-01-01T12:00:00Z", 1_000, usd="4.00")
    out = world.add("withdrawal", x, "2024-01-02T12:00:00Z", 1_000, to=world.wallet)
    tracing.add_link(world.db, out, tracing.Link(funding.txid, 0, 1_000), at=NOW)
    world.identify(out, (newer, 1_000))  # made now: late
    spend = world.add("spend", world.wallet, "2025-03-01T12:00:00Z", 1_000, usd="30.00", txid=spending.txid)
    reply = world.ledger()
    assert reply.status == 200
    body = reply.json()
    assert (body["blocking"], body["replay_stopped"]) == ([], spend)


@pytest.mark.parametrize(
    ("item", "shown"),
    [
        (
            Unchecked(4, "chain_order", 7),
            {"kind": "untraced", "event": 4, "reason": "chain_order", "other": 7},
        ),
        (Unchecked(4, "chain_date", 3), {"kind": "untraced", "event": 4, "reason": "chain_date", "other": 3}),
        (Unchecked(4, "no_transaction"), {"kind": "untraced", "event": 4, "reason": "no_transaction"}),
        # the ledger's link and confirmation blocks, and the engine's own `bad_link` (#372)
        (Unchecked(4, "bad_link"), {"kind": "untraced", "event": 4, "reason": "bad_link"}),
        (Unchecked(4, "unconfirmed"), {"kind": "untraced", "event": 4, "reason": "unconfirmed"}),
        (
            Untraced("4", "bad_link", "the engine's detail"),
            {"kind": "untraced", "event": 4, "reason": "bad_link"},
        ),
        (
            Untraced("3", "no_tracking_start", "the engine's detail"),
            {"kind": "untraced", "account": 3, "reason": "no_tracking_start"},
        ),
        # an opening allocation that would split identical outputs names them, by outpoint (ADR 0052)
        (
            Untraced("5", "opening_identical_outputs", "the engine's detail", ("ab:0", "ab:1")),
            {
                "kind": "untraced",
                "event": 5,
                "reason": "opening_identical_outputs",
                "outputs": ["ab:0", "ab:1"],
            },
        ),
    ],
)
def test_each_coin_tracing_block_renders_its_fields_adr0041_adr0046(
    item: object, shown: dict[str, object]
) -> None:
    """The ledger's chain-order blocks name the stored event they'd cross (ADR 0046 §1); the others don't.
    The ledger's and the engine's link and confirmation blocks name the event, a wallet without a tracking
    start its account, and none the engine's detail (ADR 0041, T-403, #372)."""
    assert _blocking(item) == shown


TXID = "ab" * 32


@pytest.mark.parametrize(
    ("item", "shown"),
    [
        (
            UncheckedCoin(2, TXID, "no_transaction"),
            {"kind": "untraced", "account": 2, "txid": TXID, "reason": "no_transaction"},
        ),
        (
            UncheckedCoin(2, TXID, "chain_order", 9),
            {"kind": "untraced", "account": 2, "txid": TXID, "reason": "chain_order", "other": 9},
        ),
        (
            UncheckedCoin(2, TXID, "chain_date", other_txid="cd" * 32),
            {"kind": "untraced", "account": 2, "txid": TXID, "reason": "chain_date", "other_txid": "cd" * 32},
        ),
        (
            Unchecked(4, "chain_date", other_txid="cd" * 32),
            {"kind": "untraced", "event": 4, "reason": "chain_date", "other_txid": "cd" * 32},
        ),
        (
            Untraced(f"rx{TXID}:1", "unrecorded_receipt", "the engine's detail"),
            {"kind": "untraced", "outpoint": f"{TXID}:1", "reason": "unrecorded_receipt"},
        ),
        # a transaction spending the wallet's coins that no stored event records (ADR 0041 §2)
        (
            UncheckedCoin(2, TXID, "unconfirmed", spends=True),
            {"kind": "untraced", "account": 2, "txid": TXID, "reason": "unconfirmed", "spends": True},
        ),
        (
            Untraced(f"cx{TXID}", "unclassified_output", "the engine's detail"),
            {"kind": "untraced", "transaction": TXID, "reason": "unclassified_output"},
        ),
    ],
)
def test_a_received_coins_block_names_its_wallet_and_transaction_or_its_coin_adr0041(
    item: object, shown: dict[str, object]
) -> None:
    """Never the engine's detail, free text the API doesn't promise (T-403)."""
    assert _blocking(item) == shown


@pytest.mark.parametrize(
    ("stopped", "shown"),
    [
        (None, None),
        ("12", 12),
        (f"rx{TXID}:1", {"outpoint": f"{TXID}:1"}),
        (f"cx{TXID}", {"transaction": TXID}),
    ],
)
def test_the_replay_stop_names_a_stored_event_or_a_received_coin_adr0040(
    stopped: str | None, shown: object
) -> None:
    assert _stopped(stopped) == shown


def test_unconfirmed_activity_and_an_uncovered_wallet_block_by_account_adr0041(world: World) -> None:
    """The last mempool pass (ADR 0041 §5, T-207, T-205): a transaction below the threshold paying a
    traced wallet blocks naming its txid; a wallet whose scripts the pass couldn't cover, its account."""
    script = "0014" + "77" * 20
    ac.add_addresses(world.db, [(script, None)], entity_id=1, tax_account_id=world.wallet, source="manual")
    set_tip(world.db, Tip(f"{200:064x}", 200))
    cover(world.db)  # scanned through it (#465)
    # no pass holds at that tip: every traced wallet is unchecked, and the pending one is named
    world.mempool.set(MempoolView((PendingActivity("receive", script, "ab" * 32, 0, 5_000),), None, None))
    reply = world.ledger()
    assert reply.status == 200
    assert reply.json()["blocking"] == [
        {"kind": "untraced", "account": world.wallet, "txid": "ab" * 32, "reason": "unconfirmed"},
        {"kind": "untraced", "account": world.wallet, "reason": "mempool_unchecked"},
    ]  # `world.manual` owns no script, so there is nothing of it to check
