"""The doxx rules at their edges (`doxx.engine`, ADR 0010; T-504, T-511): result order, outpoint
parsing, which holder a rule takes its source from, and the exact messages of invalid input.
Synthetic data only."""

from __future__ import annotations

import re

import pytest

from coinacct.doxx.engine import (
    Coin,
    DoxxError,
    Override,
    Received,
    Suggestion,
    Tag,
    Tx,
    doxx,
)

K = frozenset({"exch", "boss"})  # the parties that know the user's identity


def mine(outpoint: str, address: str) -> Coin:
    return Coin(outpoint, address, True)


def theirs(outpoint: str, address: str, entity: str | None = None) -> Coin:
    return Coin(outpoint, address, False, entity)


def test_tags_come_by_txid_then_vout_as_a_number() -> None:
    # `doxx`: "by outpoint (txid, then vout)": t:9 before t:10, which text order would swap
    outputs = tuple(mine(f"t:{i}", f"O{i}") for i in range(11))
    result = doxx([Tx("t", (mine("a:0", "A"),), outputs)], K, [Received("a:0", "exch")])
    assert [t.outpoint for t in result.tags] == ["a:0"] + [f"t:{i}" for i in range(11)]


def test_unresolved_facts_come_by_txid_then_vout_a_malformed_outpoint_first_t511() -> None:
    # `_key`: an outpoint that isn't txid:vout sorts as vout -1, before every output of that "txid"
    facts = [Received(p, "exch") for p in ("zz:10", "zz", "zz:9", "zz:0")]
    result = doxx([], K, facts)
    assert [(u.outpoint, u.why) for u in result.unresolved] == [
        ("zz", "not_owned"),
        ("zz:0", "not_owned"),
        ("zz:9", "not_owned"),
        ("zz:10", "not_owned"),
    ]


def test_an_outpoints_txid_is_everything_before_its_last_colon() -> None:
    # `_vout`, `_key`, `_spend_order`, `_check_txs` and the reuse rule all read "p:q:5" as txid "p:q",
    # vout 5: it isn't an output of tx "p", so u needn't come after p (p spends u's output)
    u = Tx("u", (mine("p:q:5", "A"), mine("p:r:1", "A")), (theirs("u:0", "X", "exch"),))
    p = Tx("p", (theirs("u:0", "X", "exch"),), (mine("p:0", "A"),))
    result = doxx([p, u], K)
    assert result.tags == (
        Tag("p:0", "exch", "certain", "address_reuse", "p:q", "p:q:5"),
        Tag("p:q:5", "exch", "certain", "paid_to", "u"),
        Tag("p:r:1", "exch", "certain", "paid_to", "u"),
    )
    assert result.suggested == (Suggestion("p:0", "exch", "p"),)


def test_reuse_strengthens_a_later_coin_from_an_earlier_certain_one_adr0010() -> None:
    # z:0 is only inferred (paid to K in a mixing tx); t1:0, first at A, is certain: reuse lifts z:0
    t1 = Tx("t1", (theirs("e:0", "E"),), (mine("t1:0", "A"),))
    t2 = Tx("t2", (mine("z:0", "A"), theirs("y:0", "Y")), (theirs("t2:0", "X", "exch"),), mixing=True)
    result = doxx([t1, t2], K, [Received("t1:0", "exch")])
    assert result.tags == (
        Tag("t1:0", "exch", "certain", "received_from"),
        Tag("z:0", "exch", "certain", "address_reuse", "t1", "t1:0"),
    )


def test_the_cluster_spreads_from_the_strongest_holder_first_t504() -> None:
    # Y holds a certain tag, B an inferred one; C is co-spent with both. C's tags name the co-spend
    # with the certain holder (s1, y:0), not the one with the inferred holder, though "B" < "Y"
    m = Tx("m", (mine("b:1", "B"), theirs("w:0", "W")), (theirs("m:0", "X", "exch"),), mixing=True)
    s1 = Tx("s1", (mine("y:0", "Y"), mine("c:1", "C")), (theirs("s1:0", "S", "shop"),))
    s2 = Tx("s2", (mine("b:2", "B"), mine("c:2", "C")), (theirs("s2:0", "S", "shop"),))
    result = doxx([m, s1, s2], K, [Received("y:0", "exch")])
    cluster = {t.outpoint: t for t in result.tags if t.reason == "cluster_backward"}
    assert cluster == {
        "c:1": Tag("c:1", "exch", "inferred", "cluster_backward", "s1", "y:0", heuristic=True),
        "c:2": Tag("c:2", "exch", "inferred", "cluster_backward", "s1", "y:0", heuristic=True),
    }


def test_a_hop_cut_for_one_entity_doesnt_stop_the_others_t511() -> None:
    # the user removed boss from every coin at B: boss stops there; exch, sorted after it, still
    # crosses B to C
    s1 = Tx("s1", (mine("a:0", "A"), mine("b:1", "B")), (theirs("s1:0", "S", "shop"),))
    s2 = Tx("s2", (mine("b:2", "B"), mine("c:2", "C")), (theirs("s2:0", "S", "shop"),))
    removals = [Override("b:1", "boss", False), Override("b:2", "boss", False)]
    result = doxx([s1, s2], K, [Received("a:0", "boss"), Received("a:0", "exch")], removals)
    assert result.tags == (
        Tag("a:0", "boss", "certain", "received_from"),
        Tag("a:0", "exch", "certain", "received_from"),
        Tag("b:1", "exch", "inferred", "cluster_backward", "s1", "a:0", heuristic=True),
        Tag("b:2", "exch", "inferred", "cluster_backward", "s1", "a:0", heuristic=True),
        Tag("c:2", "exch", "inferred", "cluster_backward", "s2", "b:2", heuristic=True),
    )


def test_a_hop_names_the_lowest_holder_by_vout_when_the_co_spent_coin_lost_its_tag_t504() -> None:
    # `_holding`: b:0 (co-spent with C) had exch removed, so the hop names the lowest coin at B that
    # holds it, x:9 before x:10. Tx "a", spending from B alone, comes first and forms no cluster.
    a = Tx("a", (mine("x:9", "B"), mine("x:10", "B")), (theirs("a:0", "S", "shop"),))
    s = Tx("s", (mine("b:0", "B"), mine("c:0", "C")), (theirs("s:0", "S", "shop"),))
    result = doxx([a, s], K, [Received("x:10", "exch")], [Override("b:0", "exch", False)])
    assert Tag("c:0", "exch", "inferred", "cluster_backward", "s", "x:9", heuristic=True) in result.tags


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (([], frozenset({""})), "identity is a frozenset of entity names"),
        ((["not a tx"], K), "txs is a sequence of Tx"),
        (([], K, ["r"]), "received is a sequence of Received"),
        (([], K, [Received("", "exch")]), "a received coin names its outpoint and entity"),
        (([], K, (), ["o"]), "overrides is a sequence of Override"),
        (
            ([], K, (), [Override("", "exch", True)]),
            "an override names its outpoint and entity, and whether it is present",
        ),
        (
            ([], K, (), [Override("a:0", "", True)]),
            "an override names its outpoint and entity, and whether it is present",
        ),
        (
            ([Tx("t", (mine(":0", "A"),), ())], K),
            "tx 't': a coin is a Coin with its outpoint (txid:vout) and address",
        ),
        (
            ([Tx("t", ("not a coin",), ())], K),  # type: ignore[arg-type]
            "tx 't': a coin is a Coin with its outpoint (txid:vout) and address",
        ),
        (
            (
                [
                    Tx("t", (mine("u:0", "A"),), (mine("t:0", "A"),)),
                    Tx("u", (mine("t:0", "A"),), (mine("u:0", "A"),)),
                ],
                K,
            ),
            "the transactions spend each other's outputs in a cycle",
        ),
    ],
)
def test_invalid_input_is_refused_with_its_whole_message_t511(args: tuple[object, ...], message: str) -> None:
    with pytest.raises(DoxxError, match=f"^{re.escape(message)}$"):
        doxx(*args)  # type: ignore[arg-type]
