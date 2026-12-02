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

- **It follows ADR 0041 §2.1's oldest-first order.** A link puts a lot's sats on a coin when they arrive. A draw happens later, when a received coin takes sats from the pool. So the linked sats were on coins first.
- **It needs no fractions.** Pro rata would split single sats.
- **It doesn't depend on input order.** Following the input coins would make the result depend on the order of a transaction's inputs. ADR 0041 §2.3 rules that out for outputs.

The same order applies to the fee, which ADR 0041 §2.2 fills between the leaving outputs and the change.

### Consequences

- **Good:** each traced coin's linked and drawn sats are known exactly, so the allocation replaces a definite set.
- **Bad:** where the payment took the linked sats, the change holds drawn sats, and the allocation replaces them. Their 2024 lot is replaced, not kept. Drawn first would have kept it.
- **The reports state this position** with the others (PLAN §8).

## References

- ADR 0041 §2 and §5; ADR 0008 §6; Rev. Proc. 2024-28.
- THREAT_MODEL T-509 and T-508.
