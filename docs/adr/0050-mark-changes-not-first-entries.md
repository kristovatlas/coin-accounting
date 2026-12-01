---
status: proposed
amends: 0041
date: 2026-11-30
deciders: repository owner (human), drafted by Claude Code
---

# 0050: Coin tracing marks changes after the fact, not first entries

Amends [ADR 0041](0041-utxo-tracing-in-the-lot-engine.md) §5, "After-the-fact edits". Decided by the owner on #505 (option (c), 2026-11-30).

## Context and Problem Statement

ADR 0041 §5 has the audit trail and every report mark two kinds of coin tracing record:
- a link edit made after its coin was spent
- a tracking start date set or changed after a coin it reclassifies arrived

A mark changes no figure. It shows that a record was entered after the chain had settled what the record changes, so a reader can see where a record could have been chosen with hindsight (T-508).

Read literally, §5 marks nearly everything a new user enters. Users record their history after it happened: every link for a coin already spent, and every wallet's first tracking start, is entered after the coins it describes. Marks on every record of an honest onboarding stop meaning anything.

## Considered Options

1. **(a) Keep §5 as written:** mark every late record, first entries included.
2. **(b) Mark nothing entered before the user's first report:** before any figure was shown, no record could be tuned to one. The app would have to store when the first report ran, and a forgotten coin recorded later would be marked, though that is the most innocent case.
3. **(c) Mark changes only, not first entries.**

## Decision Outcome

Chosen option: **(c)**.

- **Not marked, however late:**
  - **a link's first entry:** the first change-log row of a link record (one event's link to one output, `event:txid:vout`), when it adds the link. Another event's link to the same output is its own record, and its first entry isn't marked either.
  - **an account's first tracking start:** its first change-log row, when it names no earlier start.
- **Marked, as §5 says:**
  - **a link's later rows,** after its coin's first confirmed spend: its removal, or the link entered again after a removal. A removal is always a change, even with no row before it (the log was changed outside the app, T-408's trust limit).
  - **a later tracking start,** set or changed after a coin it reclassifies arrived. It is judged against the last start the account had: for a change, the old start; for a start set again after a removal, the start removed; for a first logged row that names an earlier start, the start it names. The coins between the two are the ones reclassified.
- **Unchanged:** a removal of a tracking start classifies no coin, since the wallet then blocks (§3). The whole-wallet FIFO setting's late change is still flagged late with the choices (§5). Figures use the current records.

### Why

Gaming the figures means changing a record that was already there, after its result was visible.
- **A first entry can't be held back to tune the result.** A coin that arrives after the tracking start, with no link, blocks every report until it is linked.
- **First links are facts (§5: "A link is a fact, not a choice of lots").** That holds for a coin before the tracking start too. It draws from the pool until linked, so linking it is optional, and under this ADR its first link isn't marked even when entered after the coin was spent. That is §5's existing position, applied to first entries. A changed link is still marked.

### Consequences

- **Good:** onboarding shows no marks. A mark now means a record was changed after the fact, which is what the audit reader needs to see.
- **Bad:** a first link entered after a coin was spent, for a coin before the tracking start (a pool draw until linked), is no longer marked, and neither is another event's first link to an output already linked in part. Such a link can move a coin's basis from the pool to a lot chosen after the sale, and **no report shows that it came late**: the reports and the audit trail don't list links or when they were entered. Only the change log (and so the input hash) and the coin tracing view's link list, which shows each link's entry time, record it.
- **Input hash:** a report's input hash covers its marks (T-503). The input-hash format that adds them is new in the same PR as this ADR (#505), so no released format changes meaning.
