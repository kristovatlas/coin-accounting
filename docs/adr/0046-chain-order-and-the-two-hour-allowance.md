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
- **Block time:** the timestamp a miner writes in a block. Consensus only requires it to be later than the **median time past** (MTP), the median of the previous 11 blocks' times. A node also refuses a block dated more than two hours ahead of its own clock, but that is each node's check, not a consensus rule. So a block can carry an earlier time than the block before it, and one block dated ahead can sit about two hours or more above the blocks that follow it.
- **Chain order:** block height, then the transaction's position in its block, then ADR 0041's canonical output order (ADR 0041 §4).
- **Moment and tax date:** the engine gets each disposal's, transfer's and chain event's **moment** (UTC) and **tax date** (the moment's date in the user's time zone, which sets the holding period). An acquisition carries only a tax date. The engine refuses an event whose moment or tax date is earlier than the last event's ("out of time order", "out of date order").
- **Chain events:** the engine's `WalletTx` (a wallet transaction) and `Received` (a coin from outside the user's wallets), each at its block time today. Off-chain events (an exchange sale or withdrawal) carry the time the exchange or the user recorded.
- **An arrival event** is an acquisition into a wallet, or a withdrawal's moved lots (ADR 0041 §1). It **links** the outputs its lots arrived in.
- **The pool** is a wallet's lots on no coin. A `Received` coin's unlinked part draws from it before the wallet's tracking start, and blocks after it (`unrecorded_receipt`; ADR 0041 §4).
- **The factual checks** compare a chain event's time with a recorded time: a lot choice's or setting's lateness (`identified_at` against `Transfer.at`, T-508; ADR 0041 §5's marks), a coin's arrival against the tracking start (`Received.at`: draw or `unrecorded_receipt`), and the two-hour allowance (ADR 0041 §1).

**Problem 1: chain order and time order disagree.** Two chain events in consecutive blocks can have decreasing block times. Chain order puts the first one first; time order puts it second. The engine needs both, so the run raises. A spend in the next block can even carry an earlier tax date than the coin it spends, across a midnight.

**Problem 2: the two-hour allowance comes after the coin.** ADR 0041 §1 lets a lot enter a wallet up to two hours after its linked output's block time, for block-time drift. §4 counts "only lots in the pool when the coin arrived, with the two-hour allowance". But in time order, such an arrival comes after its coin's `Received`:
- **before the tracking start,** the `Received` fills the coin from the pool, or with a placeholder of unknown basis, and the later link then fails (`bad_link`)
- **after the tracking start,** the coin blocks as `unrecorded_receipt`, though the link covers it

**Not built yet:** ADR 0041 §4 and §5 say a transaction's position in its block is "stored with each cached transaction". It isn't: `tx_cache` (migration m0002) has the txid, block hash, height and data, and `_encode` keeps only the block time, inputs and outputs. Every option below except 2d needs it. PLAN §7's user override of a block time isn't built either.

Today the engine docstring asks `services/` to fix both problems (`tax/engine.py`, "The caller's part"), and #293 lists the checks. Each fix changes moments, and so possibly tax dates, lot order and lateness. That needs an ADR (ENGINEERING §4.1).

## Decision Drivers

- **No lot's basis or holding period changes silently** (T-501, T-507). A rare case blocks with a clear message (ADR 0041's "nothing figured silently").
- **Recorded facts stay as recorded**: an exchange's timestamp, a block's time. A factual check never uses a time the app derived.
- **Identification timing** (ADR 0008 §4, ADR 0041 §5): a change must not make a late choice look on time.
- **No date moves in the taxpayer's favour unseen:** a later date can turn short-term into long-term at the one-year line, or move a sale into the next tax year at 31 December.
- **Small enough to build before dogfooding.** The engine stays pure (architecture §2).

## Considered Options

### Common to 1a and 1b
- **Chain position in the cache:** a column for the position in block on `tx_cache`, filled over F2 (`getblock`, already allowlisted). It is block-backed, so a reorg drops it with its row (T-207). Rows cached before it are refetched; a row without one blocks.
- **Event-model fields:** `WalletTx` and `Received` carry height, position and the output's rank in the canonical order (two `Received` coins from one transaction share a height and position; ADR 0041 §4 orders their draws by the canonical order), and the raw block time in its own field, `recorded_at`, for the factual checks. The engine checks chain order among chain events, so a caller bug fails closed. The fields run through the late-choice replay (ADR 0040), untracing and the 2025 opening allocation, and go into the input hash (T-503). Each needs tests.

### Problem 1
- **1a. The engine orders chain events by chain position, and off-chain events by time.** Block times stay the moments and tax dates.
  - **Tax:** no date moves. But a spend can carry an earlier tax date than its coin, and the engine must accept dates out of order among chain events.
  - **Cost:** high. On top of the common part, a merge of two orders in the engine (chain and off-chain events still need one sequence) and acceptance of out-of-order dates, through the replay, untracing and the opening allocation.
- **1b. `services/` gives each chain event an ordering moment.** In chain order, across all of the run's chain events, each one's `at` becomes the later of its block time and the previous chain event's `at`. `at` decides only where the event runs; `recorded_at` keeps the block time for the factual checks, and the tax date stays the block time's date. Moving a chain event later can still reorder it against an off-chain event: a deposit with block time 10:00, pushed to 12:00 by an earlier unrelated chain event, would run after an exchange sale at 11:00, and that sale would take other lots. So:
  - **1b-block (the agent's):** the report blocks, naming both events, wherever a chain event's `at` passes an event of any account it touches (its inputs' and outputs' owners, a leaving event's destination, a `Received` coin's wallet), or falls on another date than its block time. The user corrects a timestamp (an exchange record, or a block time override) or the link. Nothing is reordered against an account's own events, and no tax date moves.
  - **1b-merge:** `services/` merges by account instead: chain order among chain events, and time order among the events of each account, blocking only where those conflict. It blocks less, but the engine must drop its single time order for a per-account one, and ADR 0041 §5's "the user's first sale from any account" needs a global order. A cost near 1a's.
  - **Threats:** an ordering moment depends on the user's other chain events, so a reorg (T-506) or a newly imported wallet can shift another event's `at`. Each run recomputes it from the cache. The input hash changes (T-503), and a shift that would matter blocks under 1b-block. A third party's coin in a block dated ahead can push the user's following chain events by about two hours or more; the same rules apply. No new data or flow.
  - **Cost:** medium. The common part, a pure function in `services/` with the block reason, and tests. The engine changes as the common part says, but keeps one order.
- **1c. Use the median time past as each chain event's moment.** MTP never decreases along the chain, and depends on no other user event.
  - **Tax:** MTP is about an hour behind the block time, for every chain event. Every event in the hour after a local midnight moves a day earlier. That is a systematic shift, against ADR 0041 §1's and §4's "block time".
  - **Cost:** medium: a new cached field per block (`getblockheader`'s `mediantime`, already allowlisted; F2) with T-207's checks, and the common part's event fields.

### User overrides of a block time
PLAN §7 lets the user override an inaccurate block time with an exchange-recorded time. Under 1b, when built:
- **The override sets the event's tax date, and the clamp starts from it.** 1b-block's checks apply to it as to a block time: an override that would pass an event of a touched account, or push a later chain event onto another date, blocks.
- **The factual checks keep the block time** (`recorded_at`), the chain's own record, so an override can't make a late choice look on time or move a coin across the tracking start.
- **It is a change-logged edit** (T-408), in the input hash (T-503), and the report shows the block time beside it.

### Problem 2
- **2a. The engine settles each `Received` later.** It holds a `Received` until the run passes its block time plus two hours, or reaches an event of that wallet other than an arrival, or ends. Arrivals into the wallet in that window are applied first; then the coin takes its links and draws.
  - **Tax:** none beyond ADR 0041 as written. It is the only option that also gives the pool its two-hour allowance for unlinked lots. Every recorded moment stays as it is.
  - **Threats:** none new. A reorged-out `Received` simply never settles (T-506).
  - **Cost:** high. Acquisitions carry only a tax date today, so the engine needs their moments too. A pending queue must work through the replay (ADR 0040), untracing and the 2025 opening allocation.
- **2b. `services/` places an allowed link before its coin.** An arrival linked to an output, recorded after that output's raw block time and within two hours of it, is placed just before the coin's `Received`. A withdrawal takes the coin's `at`. An acquisition has no moment in the engine, so only its place in the input moves; its stored `event.at` in `services/` is unchanged. If the move would change the arrival's tax date, or pass another event of its source account or wallet, the report blocks instead, naming both, and says the arrival can instead be linked through a txid note (ADR 0041 §1).
  - **Tax:** no lot's basis or holding period changes: the move happens only where nothing else is reordered and no date changes. A moved withdrawal's choice is judged against the block time (its `recorded_at`), the earlier of the two recorded facts: a choice made between the block and the exchange's time is warned about as late. That is the conservative reading, since the block shows the coins had left by then.
  - **The pool:** the allowance covers links only. An unlinked arrival a few minutes after a coin doesn't count for that coin's draw. A shortfall is a placeholder, which blocks until the user links the arrival. A large enough pool draws other lots, oldest first. The report notes each draw already (ADR 0041 §4).
  - **Threats:** none new. T-508 warns more, not less.
  - **Cost:** low beyond 1b: a pass in `services/` after the ordering moments, a block reason, and tests.
- **2c. `services/` moves the `Received` later instead,** to its last link's moment, and every later chain event with it (1b's clamp).
  - **Tax:** later chain events move up to two hours, so more of them meet 1b-block's checks and block. The tracking-start test must still use the block time.
  - **Cost:** low to medium. Rejected by the agent: it moves more events than 2b.
- **2d. Drop the allowance.** An arrival must be recorded no later than its coin's block time; the user edits the record otherwise. Rejected by the agent: it makes the user change an exchange's timestamp, error-prone and itself a change-logged edit.

## Decision Outcome (proposed)

**The agent's recommendation: 1b-block and 2b.**

1. **Chain order (1b-block).** `services/` gives the engine chain events in chain order (height, position, the output's canonical rank), each with an ordering moment `at`, the later of its block time (or the user's override) and the previous chain event's `at`, and the raw block time as `recorded_at`. The tax date is the block time's (or override's) date. The report blocks, naming both events, where `at` would pass an event of an account the chain event touches, or fall on another date. The engine refuses chain events out of chain order.
2. **The factual checks use `recorded_at`:** lateness (T-508, ADR 0041 §5), the tracking start (draw or `unrecorded_receipt`), and the two-hour allowance, measured from the raw block time.
3. **The allowance (2b).** ADR 0041 §1's two-hour allowance applies to links. `services/` places an allowed linked arrival just before its coin's `Received`. Where that would change the arrival's tax date, or reorder it against another event of its accounts, the report blocks and names the txid-note remedy.
4. **The pool.** ADR 0041 §4's "with the two-hour allowance" is struck: a coin draws from the lots in the pool when it runs. A draw made just before an unlinked arrival into the same wallet within two hours is marked on the report.
5. **The cache.** The implementing PR adds the position in block to `tx_cache`, making ADR 0041 §4's and §5's "stored with each cached transaction" true.

If the owner wants the pool's allowance kept as written, 2a is the option that gives it.

### Consequences

- **Good:** ordinary wallets run without raising. Allowed links work before and after the tracking start.
- **Good:** no tax date moves, and no factual check uses a derived time. The engine keeps one order.
- **Bad:** the engine's event model grows (chain position, `recorded_at`), through the replay, untracing and the opening allocation, and the cache gains a column. That is more than #293's `services/` checks.
- **Bad:** a chain event's place can move by the drift, about two hours or more after a block dated ahead. Where that would matter, the report blocks until the user edits a timestamp or a link.
- **Bad:** a withdrawal recorded after its block can be warned about as late, and an unlinked arrival right after a coin can leave a placeholder.
- **Binding documents:** this PR adds "ADR 0046 (proposed)" text to PLAN §7 and THREAT_MODEL T-501, T-503, T-506 to T-509, as with ADR 0024 and ADR 0039. If the owner rejects it, those lines go with it.
- **When accepted:** the implementing PR updates the engine docstring and #293's checks, with tests for each case in #299.

## Open questions for the owner

1. Problem 1: ordering moments with blocks (1b-block, recommended), a per-account merge (1b-merge), or chain position in the engine (1a)?
2. Where an ordering moment would fall on another date: block (recommended), or keep the block time's date (needs the engine to accept dates out of order, 1a's cost)?
3. Problem 2: links only (2b, recommended), or the pool's allowance as well (2a)?
4. Under 2b: block where the move would change a tax date or reorder events (recommended), or move anyway?
5. A moved withdrawal's choice judged against the block time (recommended), or against the exchange's time?
6. A block time override: sets the tax date and the order only, with the factual checks on the block time (recommended), or replaces the block time everywhere?

## References

- ADR 0008 §2, §4; ADR 0024; ADR 0039; ADR 0040; ADR 0041 §1, §4, §5, §6; ADR 0043
- PLAN §7; architecture §2, §5 (F2); THREAT_MODEL T-207, T-408, T-501, T-503, T-506 to T-509
- `tax/engine.py` (module docstring, `Received`, `WalletTx`, `_choose`, `_checked_moment`); `storage/chain_cache.py` (`_encode`); migration `m0002_chain_cache`; `services/ledger.py`
- #293, #299, #372
