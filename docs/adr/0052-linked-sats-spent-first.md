---
status: proposed
amends: 0041
date: 2026-12-02
deciders: repository owner (human), drafted by Claude Code
---

# 0052: Within one lot, a traced transaction spends the linked sats first

Amends [ADR 0041](0041-utxo-tracing-in-the-lot-engine.md) §5, "The 2025 opening allocation". Raised by the review panel on #623.

## Context and Problem Statement

ADR 0041 §5 has a coin-traced wallet's 2025 opening allocation replace every fragment on the wallet's coins that traces back to a pool draw or a placeholder, and keep every fragment that traces back to a link.

One lot can be both. Say a withdrawal links 0.4 BTC of a lot to one coin, and the lot's other 0.6 BTC sit in the pool until a coin received from outside draws them. If a transaction then spends both coins, tracing (ADR 0041 §2) only knows the lot's sats, oldest lot first. It doesn't know which of the lot's sats went to the payment and which to the change. §5 needs to know, because only the change is still held on 2025-01-01, and the allocation replaces only its drawn sats.

## Considered Options

1. **Linked sats first:** within one lot, the sats a link placed leave before those drawn from the pool.
2. **Drawn sats first.**
3. **Pro rata:** each output takes the lot's linked and drawn sats in proportion.
4. **Follow the input coins:** each output takes its lot's sats from the coins it spends, in input order.

## Decision Outcome

Chosen option: **1, linked sats first**.

- **It is a new tie-break within one lot, chosen by timing.** ADR 0041 §2.1 orders different lots by when each reached the user; it says nothing about one lot's linked and drawn sats. This rule adds that order, in the same spirit: a link puts a lot's sats on a coin when they arrive, and a draw happens later, when a received coin takes sats from the pool. So the linked sats were on coins first.
- **It needs no fractions.** Pro rata would split single sats.
- **It keeps §2.1's single order across the coins spent.** §2.1 takes a transaction's lots oldest first across all the coins it spends, whatever coin each sat sits on. Following the input coins would bring back a per-coin order that §2.1 set aside, and make the result depend on the order of the inputs.

The same order applies to the fee, which ADR 0041 §2.2 fills between the leaving outputs and the change.

### Consequences

- **Good:** each traced coin's linked and drawn sats are known exactly, so the allocation replaces a definite set.
- **Bad:** where the payment took the linked sats, the change holds drawn sats, and the allocation replaces them. Their 2024 lot is replaced, not kept. Drawn first would have kept it.
- **Identical outputs can differ:** with linked sats first, which of two identical outputs of one transaction (same value and script) gets a lot's linked sats depends on their place in the canonical order. An allocation that would then give them different lots blocks (`opening_identical_outputs`), as ADR 0041 §2.3 and §3 block identical outputs that tracing would give different lots. Where one lot's linked sats reached one twin and its drawn sats the other, the twins keep different lots whatever is allocated, so the block stands until the user corrects the links. That holds even after one twin was spent before 2025, as which one is left depends on position too: a coin from such twins blocks the allocation, unless a transaction spent the whole group at once.
- **The reports state this position** with the others (PLAN §8).

## References

- ADR 0041 §2 and §5; ADR 0008 §6; Rev. Proc. 2024-28.
- THREAT_MODEL T-509 and T-508.
