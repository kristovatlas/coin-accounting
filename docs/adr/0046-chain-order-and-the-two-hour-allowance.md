---
status: proposed
date: 2026-11-29
deciders: repository owner (human), drafted by Claude Code
amends: 0041
---

# 0046: Chain order and the two-hour allowance in the lot engine

_This ADR would amend ADR 0041 §1 and §4. It decides two questions from #299 (items 1 and 2). The number 0046 assumes open PR #362 keeps 0045; it is reassigned at merge if needed. Status: proposed. The recommendation below is the drafting agent's, for the owner to decide._

## Context and Problem Statement

**Terms:**
- **Block time:** the timestamp a miner writes in a block. Consensus only requires it to be later than the **median time past** (MTP), the median of the previous 11 blocks' times, and no more than two hours ahead of the nodes' clock. So a block can carry an earlier time than the block before it.
- **Chain order:** block height, then the transaction's position in its block, then ADR 0041's canonical output order (ADR 0041 §4).
- **Moment and tax date:** the engine gets each timed event's **moment** (UTC) and its **tax date** (the moment's date in the user's time zone, which sets the holding period). It refuses an event whose moment or tax date is earlier than the last event's ("out of time order", "out of date order").
- **Chain events:** the engine's `WalletTx` (a wallet transaction, at its block time) and `Received` (a coin from outside the user's wallets, at its block time). Off-chain events (an exchange sale or withdrawal) carry the time the exchange or the user recorded.
- **An arrival event** is an acquisition into a wallet, or a withdrawal's moved lots (ADR 0041 §1). It **links** the outputs its lots arrived in.
- **The pool** is a wallet's lots on no coin. A `Received` coin's unlinked part draws from it before the wallet's tracking start, and blocks after it (`unrecorded_receipt`; ADR 0041 §4).

**Problem 1: chain order and time order disagree.** Two chain events in consecutive blocks can have decreasing block times. Chain order puts the first one first; time order puts it second. The engine needs both, so the run raises. A spend in the next block can even carry an earlier tax date than the coin it spends, across a midnight.

**Problem 2: the two-hour allowance comes after the coin.** ADR 0041 §1 lets a lot enter a wallet up to two hours after its linked output's block time, for block-time drift. §4 counts "only lots in the pool when the coin arrived, with the two-hour allowance". But in time order, such an arrival comes after its coin's `Received`:
- **before the tracking start,** the `Received` fills the coin from the pool, or with a placeholder of unknown basis, and the later link then fails (`bad_link`)
- **after the tracking start,** the coin blocks as `unrecorded_receipt`, though the link covers it

Today the engine docstring asks `services/` to fix both (`tax/engine.py`, "The caller's part"), and #293 lists the checks. Each fix changes moments, and so possibly tax dates, lot order and lateness. That needs an ADR (ENGINEERING §4.1).

## Decision Drivers

- **No lot's basis or holding period changes silently** (T-507). A rare case blocks with a clear message (ADR 0041's driver).
- **Recorded facts stay as recorded** where possible: an exchange's timestamp, a block's time.
- **Identification timing** (ADR 0008 §4, ADR 0041 §5): a change must not make a late choice look on time.
- **Small enough to build before dogfooding.** The engine stays pure (architecture §2).

## Considered Options

### Problem 1
- **1a. The engine orders chain events by chain position.** Each chain event carries its height and position in its block (ADR 0041 §6 already lists them; the chain cache doesn't store the position yet). The engine checks chain order among chain events, and time order among the rest.
  - **Tax:** block times stay the moments and tax dates. But chain and off-chain events still need one merged order, so a monotonic key is needed anyway (1b's or 1c's). A spend can carry an earlier tax date than its coin, and the engine must accept that.
  - **Threats:** none new. The position is block-backed, so a reorg removes it with its row (T-207).
  - **Cost:** medium to high. A new ordering rule through the engine and its replay (ADR 0040), and a cache column for the position.
- **1b. `services/` clamps each chain event's moment.** In chain order, across all of the run's chain events, each moment becomes the later of its block time and the previous chain event's moment. Its tax date follows from that.
  - **Tax:** a moment moves later only by the drift, usually minutes. A tax date changes only if the move crosses a midnight in the user's time zone: then a lot's date, or a sale's, moves one day later, which can change a holding period at the one-year line or the tax year at 31 December. A spend is never dated before its coin.
  - **Lateness (T-508):** a later moment could make a link edit or whole-wallet FIFO change (ADR 0041 §5) look on time. So those checks use the block time, the earlier.
  - **Threats:** a clamped moment depends on the user's other chain events, so a reorg (T-506) or a newly imported wallet can shift another event's moment. Each run recomputes it from the cache, so the input hash (T-503) changes and the report shows it. No new data or flow.
  - **Cost:** low. One pure function in `services/` and its tests. The engine is unchanged.
- **1c. Use the median time past as each chain event's moment.** MTP never decreases along the chain, and depends on no other user event.
  - **Tax:** MTP is about an hour behind the block time, for every chain event. Every event in the hour after a local midnight moves a day earlier. That is a systematic shift, against ADR 0041 §1's and §4's "block time".
  - **Cost:** low to medium: a new cached field per block (from `getblockheader`, already allowed; F1) and T-207's checks on it.

### Problem 2
- **2a. The engine settles each `Received` later.** It holds a `Received` until the run passes its moment plus two hours, or reaches an event of that wallet other than an arrival, or ends. Arrivals into the wallet in that window are applied first; then the coin takes its links and draws.
  - **Tax:** none beyond ADR 0041 as written. It is the only option that also gives the pool its two-hour allowance for unlinked lots. Every recorded moment stays as it is, so a withdrawal's choice is judged against the exchange's time (ADR 0008 §4).
  - **Threats:** none new. A reorged-out `Received` simply never settles (T-506).
  - **Cost:** medium to high. Acquisitions carry only a tax date today, so the engine needs their moments too. A pending queue must work through the late-choice replay (ADR 0040), untracing and the 2025 opening allocation.
- **2b. `services/` places an allowed link before its coin.** An arrival linked to an output, recorded after that output's (clamped) block time and within two hours, gets the coin's moment, just before its `Received`. If that move would change the arrival's tax date, or pass another event of its source account or wallet, the report blocks instead, naming both.
  - **Tax:** no lot's basis or holding period changes: the move happens only where nothing else is reordered and no date changes. A withdrawal's choice is then judged against the block time: a choice made between the block and the exchange's time is warned about as late. That is the conservative reading, since the block shows the coins had left by then.
  - **The pool:** the allowance covers links only. An unlinked arrival a few minutes after a coin doesn't count for that coin's draw. A shortfall is a placeholder, which blocks until the user links the arrival. A large enough pool draws other lots, oldest first. The report notes each draw already (ADR 0041 §4).
  - **Threats:** none new. T-508 warns more, not less.
  - **Cost:** low: a pass in `services/` after 1b's clamp, a new block reason, and tests.
- **2c. `services/` moves the `Received` later instead,** to its last link's moment, and every later chain event with it (1b's clamp).
  - **Tax:** later chain events move up to two hours, so more tax dates cross a midnight. A deposit can land after an exchange sale that should have used its lots. The tracking-start test must still use the block time.
  - **Cost:** low to medium. Rejected by the agent: it moves more facts than 2b.
- **2d. Drop the allowance.** An arrival must be recorded no later than its coin's block time; the user edits the record otherwise. Rejected by the agent: it makes the user change an exchange's timestamp, error-prone and itself a change-logged edit.

## Decision Outcome (proposed)

**The agent's recommendation: 1b and 2b.**

1. **Chain order (1b).** `services/` gives the engine chain events in chain order, each at the later of its block time and the previous chain event's moment. The engine also gets each chain event's height and position, and refuses events out of chain order (fail closed against a caller bug). ADR 0041 §5's lateness marks use the block time.
2. **The allowance (2b).** ADR 0041 §1's two-hour allowance applies to links. `services/` gives an allowed linked arrival its coin's moment, just before the coin's `Received`. Where that would change the arrival's tax date, or reorder it against another event of its accounts, the report blocks until the user corrects the record.
3. **The pool.** ADR 0041 §4's "with the two-hour allowance" is struck: a coin draws from the lots in the pool at its moment. A draw made just before an unlinked arrival into the same wallet within two hours is marked on the report.

If the owner wants the pool's allowance kept as written, 2a is the option that gives it.

### Consequences

- **Good:** ordinary wallets run without raising. Allowed links work before and after the tracking start.
- **Good:** the engine keeps one simple order, and the changes live in `services/`, which already makes the chain checks (#293).
- **Bad:** a chain event's moment can move later by the drift, and once in a while its tax date by a day. The report shows the moment used; the audit trail keeps the block time.
- **Bad:** a withdrawal recorded after its block can be warned about as late, and an unlinked arrival right after a coin can leave a placeholder.
- **Bad:** a rare reordering case blocks until the user edits a timestamp.
- **When accepted:** the implementing PR updates the engine docstring, PLAN §7, #293's checks and T-506 and T-508, with tests for each case in #299.

## Open questions for the owner

1. Problem 1: clamp (1b), or ordering by chain position in the engine (1a)?
2. A clamped event's tax date: the clamped moment's (recommended), or the block time's?
3. Problem 2: links only (2b), or the pool's allowance as well (2a)?
4. Under 2b: block where the move would change a tax date or reorder events (recommended), or move anyway?
5. A moved withdrawal's choice judged late against the block time (recommended), or against the exchange's time?

## References

- ADR 0008 §2, §4; ADR 0040; ADR 0041 §1, §4, §5, §6; ADR 0043
- PLAN §7; architecture §2, §5 (F1); THREAT_MODEL T-207, T-503, T-506, T-507, T-508
- `tax/engine.py` (module docstring, `Received`, `WalletTx`, `_checked_moment`); `services/ledger.py`
- #293, #299, #372
