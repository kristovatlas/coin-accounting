"""The user's doxx overrides in the sell planner (ADR 0010: manual overrides persist; PLAN §5; T-505,
T-511): the planner gives every holding override to the engine and shows what it changed."""

from __future__ import annotations

from coinacct.services import doxx as service
from coinacct.services.doxx import Link
from coinacct.storage import accounts as ac
from coinacct.storage import overrides
from tests.unit.services.test_doxx import AT, World, by_coin, data, h, op, world

__all__ = ["data", "world"]  # the fixtures, re-exported for pytest

LATER = "2026-11-29T12:05:00+00:00"


def test_an_added_link_is_certain_and_manual_and_listed(world: World) -> None:
    new = overrides.set_override(world.conn, h(10), 0, world.exchange, present=True, at=AT)
    plan = world.planner.plan()
    assert by_coin(plan)[op(10, 0)] == (
        (world.exchange,),
        (Link(world.exchange, "certain", "manual", None, None, heuristic=False),),
    )
    assert [(o.id, o.txid, o.vout, o.entity_id, o.present) for o in plan.overrides] == [
        (new, h(10), 0, world.exchange, True)
    ]
    assert plan.suppressed == ()


def test_a_removed_link_stays_removed_downstream_and_is_listed_as_suppressed_t511(world: World) -> None:
    """Removing the exchange from the withdrawal's coin A takes it off the change tx2 pays B, which
    inherited it; the employer, paid in tx2, keeps its link."""
    overrides.set_override(world.conn, h(1), 0, world.exchange, present=False, at=AT)
    plan = world.planner.plan()
    entities, links = by_coin(plan)[op(2, 1)]
    assert entities == (world.employer,)
    assert {link.entity_id for link in links} == {world.employer}
    gone = {(s.outpoint, s.link.entity_id) for s in plan.suppressed}
    assert (op(2, 1), world.exchange) in gone
    assert (op(1, 0), world.exchange) in gone  # the coin named, too


def test_withdrawing_an_override_lets_the_rules_decide_again(world: World) -> None:
    held = overrides.set_override(world.conn, h(1), 0, world.exchange, present=False, at=AT)
    overrides.withdraw_override(world.conn, held, at=LATER)
    plan = world.planner.plan()
    assert world.exchange in by_coin(plan)[op(2, 1)][0]
    assert (plan.overrides, plan.suppressed) == ((), ())


def test_an_override_on_a_coin_outside_the_graph_is_unresolved(world: World) -> None:
    """A coin the graph doesn't hold as the user's (a reorg removed it, say) can't take the override:
    the plan says so rather than dropping it (T-511)."""
    overrides.set_override(world.conn, h(999), 0, world.exchange, present=True, at=AT)
    plan = world.planner.plan()
    assert service.Unresolved(op(999, 0), world.exchange, "not_owned", "override") in plan.unresolved
    assert world.exchange in plan.entities


def test_a_recorded_receipts_unresolved_entry_keeps_its_kind(world: World) -> None:
    kinds = {(u.entity_id, u.kind) for u in world.planner.plan().unresolved}
    assert (world.stranger, "received") in kinds


def test_confirming_an_inferred_heuristic_link_makes_it_certain_and_manual_t504(world: World) -> None:
    """The co-spend's suggestion for C's coin, confirmed by the user, is the user's certain link."""
    overrides.set_override(world.conn, h(5), 1, world.exchange, present=True, at=AT)
    _, links = by_coin(world.planner.plan())[op(5, 1)]
    mine = [link for link in links if link.entity_id == world.exchange]
    assert mine == [Link(world.exchange, "certain", "manual", None, None, heuristic=False)]


def test_an_added_link_propagates_to_a_reused_address(world: World) -> None:
    """A new owner added to A's coin reaches the coins paid to A's address again (tx3), certainly, by
    reuse; the coin itself has it as the user's."""
    shop = ac.add_entity(world.conn, "Shop S", "merchant", knows_identity=True)
    overrides.set_override(world.conn, h(1), 0, shop, present=True, at=AT)
    plan = world.planner.plan()
    entities, links = by_coin(plan)[op(3, 0)]  # tx3's other coin is spent in the co-spend tx6
    assert shop in entities
    assert Link(shop, "certain", "address_reuse", h(1), op(1, 0), heuristic=False) in links
