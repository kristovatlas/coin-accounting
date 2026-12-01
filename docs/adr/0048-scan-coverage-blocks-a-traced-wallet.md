---
status: accepted
date: 2026-11-30
deciders: repository owner (human), drafted by Claude Code
amends: 0041
---

# 0048: A coin-traced wallet's reports block until its scripts are scanned through the reference tip

_This ADR amends ADR 0041 (coin tracing's chain checks) with a new blocking rule. The owner decided it on #465 (2026-11-30, "block until synced"). The number 0048 assumes 0047 stays as it is; it is reassigned at merge if needed._

## Context and Problem Statement

**Terms:**
- **Scan subject:** one thing the chain sync scans (architecture §8.2, `services/imports.subjects`): a descriptor over its derived window, or a bucket of addresses no descriptor derives.
- **Coverage:** for each subject, the block range the sync has scanned, from the subject's start height to a stop block (`chain_cache.coverage`, T-210).
- **Reference tip:** the block chain data is written against: the scan target while a catch-up is under way, otherwise the last-seen tip (`chain_cache.reference_tip`).

**Problem:** coin tracing (ADR 0041) passes a wallet's received coins to the engine from the sync's activity rows. It never checks that the scan has covered the wallet's scripts through the reference tip. A coin received in a range not scanned yet isn't seen. That happens during the first sync, after a new address is added, after a descriptor's window grows (a new subject, scanned from its start), or while a catch-up is under way. Until it is seen:
- a coin received before the tracking start draws nothing, and its pool lot stays in the pool
- a coin received after the tracking start doesn't block as an unrecorded receipt
- a holdings report understates the wallet

A spend of such a coin already blocks (`uncovered`), so no disposal goes missing. But the holdings and the pool are wrong without warning.

## Considered Options

1. **Block until scanned:** a coin-traced wallet with any script not scanned through the reference tip blocks every report.
2. **Warn only:** report, with a warning that the scan is incomplete.
3. **No check:** rely on the user to wait for the sync.

## Decision Outcome

Chosen option: 1, "block until scanned" (the owner's decision on #465). It fails closed, as the other chain checks do (ADR 0041 §5).

- **The rule:** a self-custody wallet that coin tracing traces (it has a tracking start, or a standing method tracing doesn't support, as for the mempool check, ADR 0041 §5) blocks as `scan_incomplete` while any of its scripts isn't scanned: a script is scanned only when every subject holding it has coverage that starts no later than the subject's history and stops at the reference tip, by height and hash. (An address imported with an earlier start than a descriptor deriving it keeps its own subject for that earlier history, so covering the descriptor's subject alone isn't enough.) The wallet is left out of tracing in that run, like the other wallet-level blocks.
- **What counts as scanned:**
  - A subject whose history starts above the reference tip has nothing to scan yet, so it counts as scanned.
  - A descriptor's scripts count over its current window only. A wider window is a new subject, so it counts as unscanned until it has been scanned.
  - An added address renames its bucket's subject, so that bucket's scripts are unscanned until the new subject is scanned.
  - With no reference tip (no sync has caught up yet), nothing is scanned.
- **Online and offline alike:** the run reads the stored coverage in its own snapshot. A wallet already scanned through the reference tip isn't blocked offline.
- **The remedy:** let the sync finish, or sync again.

### Consequences

- **Good:** holdings, pool draws and unrecorded receipts are never computed from a partial scan.
- **Bad:**
  - Every report blocks until the first sync finishes, and again for a while after each new address or wider window. That includes offline, until a sync runs.
  - Every report also blocks briefly after each new block: during a catch-up the reference tip is the scan target, so each subject counts as unscanned until the catch-up covers it. Usually seconds; longer when a subject waits (the scan budget, a busy scan queue, ADR 0035).
- **Neutral:** the wallet's other blocks (a spend's, the mempool check's) may show alongside `scan_incomplete` while the scan is incomplete, computed from partial data. They are blocks, not figures, so nothing is reported from the partial scan; the remedy is the same.

## References

- ADR 0041 §4, §5; THREAT_MODEL T-210, T-508; PLAN §2; architecture §8.
- #465 (the finding and the owner's decision); `services/imports.scanned_scripts`, `services/ledger._unscanned`.
