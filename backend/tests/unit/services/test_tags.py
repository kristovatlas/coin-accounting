"""The tagging service (PLAN §4, M3): tags through `storage.tags`, a sync for a newly tagged address,
and the change log read back. Synthetic data only."""

from __future__ import annotations

import dataclasses
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from coinacct.domain.chain import Outpoint
from coinacct.domain.keys import PrivateKeyError
from coinacct.services.graph import InputView, OutputView, Owner, TxView, _cospend
from coinacct.services.imports import Busy, ImportRefused, Imports
from coinacct.services.tags import Tagging
from coinacct.storage import accounts as ac
from coinacct.storage import chain_cache
from coinacct.storage import tags as tags_storage
from coinacct.storage.accounts import ME
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import DataDir, open_data_dir
from coinacct.storage.db import DbBusy, open_db, open_reader

SCRIPT = "0014" + "cc" * 20
# BIP173's P2WPKH test program in regtest form, and its script (public test data).
REGTEST_ADDRESS = "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080"
REGTEST_SCRIPT = "0014751e76e8199196d454941c45d1b3a323f1433bd6"
TXID = "ab" * 32
BLOCK = "ee" * 32
AT = "2026-10-08T12:00:00+00:00"


@pytest.fixture
def data(tmp_path: Path) -> DataDir:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    return open_data_dir(str(d))


@pytest.fixture
def conn(data: DataDir) -> Iterator[sqlite3.Connection]:
    c = open_db(data)
    record_chain(c, "regtest")
    yield c
    c.close()


class Syncs:
    def __init__(self) -> None:
        self.count = 0

    def __call__(self) -> None:
        self.count += 1


@pytest.fixture
def syncs() -> Syncs:
    return Syncs()


@pytest.fixture
def tagging(data: DataDir, conn: sqlite3.Connection, syncs: Syncs) -> Tagging:
    imports = Imports(conn, lambda: open_reader(data), None)
    imports.jobs_started(syncs)
    return Tagging(conn, lambda: open_reader(data), imports, now=lambda: AT)


def test_a_newly_tagged_address_is_scanned_and_a_retag_isnt_rescanned(
    tagging: Tagging, conn: sqlite3.Connection, syncs: Syncs
) -> None:
    wallet = ac.add_tax_account(conn, "Cold storage", "self_custody")
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    assert tagging.tag_address(
        SCRIPT, text=None, entity_id=exchange, tax_account_id=None, label="", client_ids=[]
    )
    assert syncs.count == 1
    assert not tagging.tag_address(
        SCRIPT, text=None, entity_id=ME, tax_account_id=wallet, label="", client_ids=[]
    )
    assert syncs.count == 1  # the address was already scanned, whoever owns it
    [first, second] = tagging.changes("address_tag", SCRIPT)
    assert first.at == AT and second.before == first.after


def test_a_refused_tag_is_a_fixed_message_and_nothing_is_stored_or_scanned(
    tagging: Tagging, conn: sqlite3.Connection, syncs: Syncs
) -> None:
    with pytest.raises(ImportRefused) as caught:
        tagging.tag_address(SCRIPT, text=None, entity_id=ME, tax_account_id=None, label="", client_ids=[])
    assert str(caught.value) == (
        "that tag (an unknown owner, account or client; the user's address needs one self-custody"
        " account, anyone else's none; a descriptor's address changes owner only with its descriptor)"
    )
    assert ac.addresses(conn) == [] and syncs.count == 0


def test_a_private_key_in_a_label_is_refused_t703(
    tagging: Tagging, conn: sqlite3.Connection, syncs: Syncs
) -> None:
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    wif_shaped = ("K" + "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")[:52]
    with pytest.raises(PrivateKeyError):
        tagging.tag_address(
            SCRIPT, text=None, entity_id=exchange, tax_account_id=None, label=wif_shaped, client_ids=[]
        )
    assert ac.addresses(conn) == [] and syncs.count == 0  # the service lets the key refusal through first


def test_the_mixing_flag_and_its_history(tagging: Tagging) -> None:
    tagging.set_mixing(TXID, True)
    [change] = tagging.changes("tx_flag", TXID)
    assert (change.at, change.before) == (AT, None)  # logged at the service's clock
    assert change.after == {"mixing": True, "source": "user"}


def test_a_busy_db_is_busy(tagging: Tagging, monkeypatch: pytest.MonkeyPatch) -> None:
    def busy(*args: object, **kwargs: object) -> None:
        raise DbBusy("the user DB is busy")

    monkeypatch.setattr("coinacct.storage.tags.set_mixing", busy)
    with pytest.raises(Busy):
        tagging.set_mixing(TXID, True)


def test_an_address_text_is_parsed_and_stored_in_its_normal_form(
    tagging: Tagging, conn: sqlite3.Connection
) -> None:
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    tagging.tag_address(
        REGTEST_SCRIPT,
        text=REGTEST_ADDRESS.upper(),
        entity_id=exchange,
        tax_account_id=None,
        label="",
        client_ids=[],
    )
    assert ac.addresses(conn)[0].text == REGTEST_ADDRESS


@pytest.mark.parametrize(
    ("script", "text", "reason"),
    [
        (SCRIPT, REGTEST_ADDRESS, "doesn't pay to that script"),
        (REGTEST_SCRIPT, "BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4", "isn't an address of this chain"),
        (REGTEST_SCRIPT, "not an address", "isn't an address of this chain"),
    ],
)
def test_an_address_text_that_isnt_the_scripts_is_refused_t701(
    tagging: Tagging, conn: sqlite3.Connection, script: str, text: str, reason: str
) -> None:
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    with pytest.raises(ImportRefused, match=reason) as caught:
        tagging.tag_address(
            script, text=text, entity_id=exchange, tax_account_id=None, label="", client_ids=[]
        )
    assert text not in str(caught.value)
    assert ac.addresses(conn) == []


def test_a_private_key_as_address_text_gets_the_key_refusal_t703(
    tagging: Tagging, conn: sqlite3.Connection
) -> None:
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    wif_shaped = ("K" + "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")[:52]
    with pytest.raises(PrivateKeyError):
        tagging.tag_address(
            SCRIPT, text=wif_shaped, entity_id=exchange, tax_account_id=None, label="", client_ids=[]
        )


def test_without_a_recorded_chain_an_address_text_is_refused(data: DataDir, syncs: Syncs) -> None:
    c = open_db(data)  # no chain recorded yet
    try:
        imports = Imports(c, lambda: open_reader(data), None)
        tagging = Tagging(c, lambda: open_reader(data), imports, now=lambda: AT)
        exchange = ac.add_entity(c, "Some exchange", "exchange")
        with pytest.raises(ImportRefused, match="no chain is recorded") as caught:
            tagging.tag_address(
                REGTEST_SCRIPT,
                text=REGTEST_ADDRESS,
                entity_id=exchange,
                tax_account_id=None,
                label="",
                client_ids=[],
            )
        assert REGTEST_ADDRESS not in str(caught.value) and ac.addresses(c) == []
    finally:
        c.close()


# Accepting a co-spend suggestion (`doxx.cospend`, T-504): only one the server computes, logged as such,
# and only while what it rested on still holds.


class OneTx:
    """Stands in for `services.graph.Graph`: answers `tx` with a view computed from the user DB now."""

    def __init__(
        self, conn: sqlite3.Connection, stranger_text: str | None, *, confirmed: bool = True
    ) -> None:
        self.conn, self.text, self.confirmed = conn, stranger_text, confirmed
        self.extra: str | None = None  # a third input's script, unrecorded unless tagged
        if confirmed:  # as the real graph does: a confirmed transaction it read is cached in its block
            conn.execute(
                "INSERT INTO tx_cache (txid, blockhash, height, data) VALUES (?, ?, 1, '[]')"
                " ON CONFLICT DO NOTHING",
                (TXID, BLOCK),
            )

    def tx(self, txid: str, blockhash: str | None) -> TxView:
        owners = {
            a.script_hex: Owner(a.entity_id, a.tax_account_id, a.label) for a in ac.addresses(self.conn)
        }
        flag = tags_storage.mixing(self.conn, txid)
        view = TxView(
            txid,
            BLOCK if self.confirmed else None,
            3 if self.confirmed else 0,
            1_700_000_000,
            (
                InputView(Outpoint("01" * 32, 0), 40_000, SCRIPT, None, owners.get(SCRIPT)),
                InputView(
                    Outpoint("02" * 32, 1), 30_000, REGTEST_SCRIPT, self.text, owners.get(REGTEST_SCRIPT)
                ),
                *(
                    ()
                    if self.extra is None
                    else (InputView(Outpoint("03" * 32, 0), 1_000, self.extra, None, owners.get(self.extra)),)
                ),
            ),
            (OutputView(0, 69_000, "0014" + "ee" * 20, None, False, None),),
            mixing=flag,
        )
        queued = chain_cache.queued_for_review(self.conn, txid)
        return dataclasses.replace(view, cospend=_cospend(view, flag, queued=queued))


def _mine(conn: sqlite3.Connection) -> int:
    wallet = ac.add_tax_account(conn, "Cold storage", "self_custody")
    ac.add_addresses(conn, [(SCRIPT, None)], entity_id=ME, tax_account_id=wallet, source="manual", label="")
    return wallet


def _accept(
    tagging: Tagging, graph: OneTx, *, entity: int, account: int | None, script: str = REGTEST_SCRIPT
) -> bool:
    return tagging.accept_cospend(
        graph,  # type: ignore[arg-type]
        TXID,
        BLOCK,
        script,
        entity_id=entity,
        tax_account_id=account,
        label="co-spent",
    )


def test_an_accepted_suggestion_tags_the_address_as_the_users_and_logs_it_as_a_suggestion_t504(
    tagging: Tagging, conn: sqlite3.Connection, syncs: Syncs
) -> None:
    wallet = _mine(conn)
    assert _accept(tagging, OneTx(conn, REGTEST_ADDRESS), entity=ME, account=wallet) is True
    assert syncs.count == 1  # a new address is scanned
    (added,) = [a for a in ac.addresses(conn) if a.script_hex == REGTEST_SCRIPT]
    assert (added.entity_id, added.tax_account_id, added.label, added.text) == (
        ME,
        wallet,
        "co-spent",
        REGTEST_ADDRESS,
    )
    (change,) = tagging.changes("address_tag", REGTEST_SCRIPT)
    assert change.origin == "suggestion" and change.before is None


def test_an_address_co_spent_with_a_tagged_one_is_accepted_as_its_owners_t504(
    tagging: Tagging, conn: sqlite3.Connection
) -> None:
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    ac.add_addresses(
        conn, [(SCRIPT, None)], entity_id=exchange, tax_account_id=None, source="manual", label=""
    )
    graph = OneTx(conn, None)
    with pytest.raises(ImportRefused, match="only your own"):
        _accept(tagging, graph, entity=exchange, account=_mine_account(conn))
    assert _accept(tagging, graph, entity=exchange, account=None) is True
    (added,) = [a for a in ac.addresses(conn) if a.script_hex == REGTEST_SCRIPT]
    assert (added.entity_id, added.tax_account_id) == (exchange, None)


def _mine_account(conn: sqlite3.Connection) -> int:
    return ac.add_tax_account(conn, "Hot wallet", "self_custody")


def test_only_what_the_server_suggests_can_be_accepted_t504(
    tagging: Tagging, conn: sqlite3.Connection
) -> None:
    wallet = _mine(conn)
    graph = OneTx(conn, None)
    with pytest.raises(ImportRefused, match="isn't suggested"):
        _accept(tagging, graph, entity=ME, account=wallet, script="0014" + "99" * 20)
    with pytest.raises(ImportRefused, match="owner isn't one"):
        _accept(tagging, graph, entity=ac.add_entity(conn, "Someone", "person"), account=None)
    with pytest.raises(ImportRefused, match="account isn't one"):
        _accept(tagging, graph, entity=ME, account=_mine_account(conn))
    with pytest.raises(ImportRefused, match="account isn't one"):
        _accept(tagging, graph, entity=ME, account=None)
    with pytest.raises(ImportRefused, match="isn't suggested"):  # unconfirmed: nothing is suggested
        _accept(tagging, OneTx(conn, None, confirmed=False), entity=ME, account=wallet)
    tagging.set_mixing(TXID, True)  # flagged as mixing: nothing is suggested
    with pytest.raises(ImportRefused, match="isn't suggested"):
        _accept(tagging, graph, entity=ME, account=wallet)
    assert [a.script_hex for a in ac.addresses(conn)] == [SCRIPT]
    assert tagging.changes("address_tag", REGTEST_SCRIPT) == []


class Racing(OneTx):
    """The view is computed, then `meanwhile` runs before the write: an edit from another tab."""

    def __init__(self, conn: sqlite3.Connection, meanwhile: Callable[[], object]) -> None:
        super().__init__(conn, None)
        self.meanwhile = meanwhile

    def tx(self, txid: str, blockhash: str | None) -> TxView:
        view = super().tx(txid, blockhash)
        self.meanwhile()
        return view


def test_a_suggestion_for_an_address_tagged_since_is_refused_not_overwritten_t504(
    tagging: Tagging, conn: sqlite3.Connection
) -> None:
    wallet = _mine(conn)
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    graph = Racing(
        conn,
        lambda: tagging.tag_address(
            REGTEST_SCRIPT, text=None, entity_id=exchange, tax_account_id=None, label="", client_ids=[]
        ),
    )
    with pytest.raises(ImportRefused, match="tagged since"):
        _accept(tagging, graph, entity=ME, account=wallet)
    (kept,) = [a for a in ac.addresses(conn) if a.script_hex == REGTEST_SCRIPT]
    assert (kept.entity_id, kept.tax_account_id) == (exchange, None)
    assert [c.origin for c in tagging.changes("address_tag", REGTEST_SCRIPT)] == ["user"]


def test_a_suggestion_is_refused_if_the_transaction_was_flagged_as_mixing_since_t504(
    tagging: Tagging, conn: sqlite3.Connection
) -> None:
    wallet = _mine(conn)
    with pytest.raises(ImportRefused, match="rested on changed"):
        _accept(tagging, Racing(conn, lambda: tagging.set_mixing(TXID, True)), entity=ME, account=wallet)
    assert [a.script_hex for a in ac.addresses(conn)] == [SCRIPT]


def test_a_suggestion_is_refused_if_the_co_spent_input_was_retagged_since_t504(
    tagging: Tagging, conn: sqlite3.Connection
) -> None:
    wallet = _mine(conn)
    other = _mine_account(conn)
    retag = lambda: tagging.tag_address(  # noqa: E731 - the edit from another tab
        SCRIPT, text=None, entity_id=ME, tax_account_id=other, label="", client_ids=[]
    )
    with pytest.raises(ImportRefused, match="rested on changed"):
        _accept(tagging, Racing(conn, retag), entity=ME, account=wallet)
    assert [a.script_hex for a in ac.addresses(conn)] == [SCRIPT]


def test_a_suggestion_is_refused_if_the_co_spent_third_partys_input_was_retagged_since_t504(
    tagging: Tagging, conn: sqlite3.Connection
) -> None:
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    other = ac.add_entity(conn, "Another exchange", "exchange")
    ac.add_addresses(
        conn, [(SCRIPT, None)], entity_id=exchange, tax_account_id=None, source="manual", label=""
    )
    retag = lambda: tagging.tag_address(  # noqa: E731 - the edit from another tab
        SCRIPT, text=None, entity_id=other, tax_account_id=None, label="", client_ids=[]
    )
    with pytest.raises(ImportRefused, match="rested on changed"):
        _accept(tagging, Racing(conn, retag), entity=exchange, account=None)
    assert [a.script_hex for a in ac.addresses(conn)] == [SCRIPT]


def test_a_suggestion_is_refused_if_another_co_spent_input_was_tagged_as_someone_elses_since_t504(
    tagging: Tagging, conn: sqlite3.Connection
) -> None:
    # the user chose from a view with one owner; another tab now shows a shared spend
    wallet = _mine(conn)
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    other = "0014" + "dd" * 20
    graph = Racing(
        conn,
        lambda: tagging.tag_address(
            other, text=None, entity_id=exchange, tax_account_id=None, label="", client_ids=[]
        ),
    )
    graph.extra = other
    with pytest.raises(ImportRefused, match="rested on changed"):
        _accept(tagging, graph, entity=ME, account=wallet)
    assert {a.script_hex for a in ac.addresses(conn)} == {SCRIPT, other}


def test_a_suggestion_from_a_transaction_a_reorg_removed_since_is_refused_t506(
    tagging: Tagging, conn: sqlite3.Connection
) -> None:
    # what `chain_cache.invalidate_above` does to an orphaned transaction: queued, and uncached
    wallet = _mine(conn)

    def reorg() -> None:
        conn.execute("INSERT INTO review_queue (txid) VALUES (?)", (TXID,))
        conn.execute("DELETE FROM tx_cache WHERE txid = ?", (TXID,))

    with pytest.raises(ImportRefused, match="waits for review"):
        _accept(tagging, Racing(conn, reorg), entity=ME, account=wallet)
    assert [a.script_hex for a in ac.addresses(conn)] == [SCRIPT]


def test_a_suggestion_from_a_transaction_queued_for_review_is_refused_t506(
    tagging: Tagging, conn: sqlite3.Connection
) -> None:
    # queued but still cached in that block: refused until the review is done
    wallet = _mine(conn)
    graph = Racing(conn, lambda: conn.execute("INSERT INTO review_queue (txid) VALUES (?)", (TXID,)))
    with pytest.raises(ImportRefused, match="waits for review"):
        _accept(tagging, graph, entity=ME, account=wallet)
    assert [a.script_hex for a in ac.addresses(conn)] == [SCRIPT]


def test_a_transaction_queued_for_review_offers_nothing_to_accept_t506(
    tagging: Tagging, conn: sqlite3.Connection
) -> None:
    # the graph and the accept route agree: a queued transaction, cached again in a block, is withheld
    wallet = _mine(conn)
    conn.execute("INSERT INTO review_queue (txid) VALUES (?)", (TXID,))
    graph = OneTx(conn, None)
    cospend = graph.tx(TXID, BLOCK).cospend
    assert cospend is not None and cospend.withheld == "queued_for_review" and cospend.suggestions == ()
    with pytest.raises(ImportRefused, match="isn't suggested"):
        _accept(tagging, graph, entity=ME, account=wallet)


def test_a_suggestion_from_a_transaction_the_graph_didnt_cache_is_refused(
    tagging: Tagging, conn: sqlite3.Connection
) -> None:
    # the tip moved while the graph read it, so it wasn't cached: read it again
    wallet = _mine(conn)
    graph = Racing(conn, lambda: conn.execute("DELETE FROM tx_cache WHERE txid = ?", (TXID,)))
    with pytest.raises(ImportRefused, match="no longer known"):
        _accept(tagging, graph, entity=ME, account=wallet)
    assert [a.script_hex for a in ac.addresses(conn)] == [SCRIPT]


def test_storage_refuses_a_suggestion_without_what_it_rested_on(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="rested on"):
        tags_storage.tag_address(
            conn,
            REGTEST_SCRIPT,
            text=None,
            entity_id=ME,
            tax_account_id=None,
            label="",
            client_ids=(),
            at=AT,
            origin="suggestion",
        )
