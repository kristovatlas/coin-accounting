---
status: proposed
date: 2026-11-29
deciders: repository owner (human), drafted by Claude Code
---

# 0047: A rejected suggestion is remembered per address and owner

_This ADR adds a kind of stored data to PLAN §2, which ADR 0038 says needs an ADR: PLAN §3's remembered suggestion rejections (M4). The number 0047 assumes open PRs #362 and #383 keep 0045 and 0046; it is reassigned at merge if needed._

## Context and Problem Statement

**Terms:**
- **A co-spend suggestion** (`doxx/cospend.py`, PR #407): an input address the user DB doesn't hold, spent in one transaction together with a recorded input. The app suggests it may belong to the recorded input's owner, because wallets usually spend only their own coins together. Each suggestion names its **candidates**: every owner among the transaction's recorded inputs, and, for the user, the user's accounts among them.
- **An owner** is an `entity` (PLAN §2): the user, or an exchange, employer, person and so on.
- **Accepting** a suggestion tags the address as the chosen owner's (`POST /api/tags/cospend`), logged in the change log with origin `suggestion` (T-504).

PLAN §3 says: "Suggestions are never auto-applied. The user accepts or rejects each one, **rejections are remembered**, and the tag records its provenance." Accepting is built (#407, #408). Rejecting isn't: today a suggestion the user ignores comes back every time the transaction is opened, and again in every other transaction that co-spends the same address.

A rejection is a fact the user enters, and it can't be recomputed from the node. PLAN §2 doesn't list it, so ADR 0038 asks for an ADR before its migration (ADR 0038's Consequences name this case). Three questions need answers:

1. **What does a rejection cover?** One transaction's suggestion, or the claim "this address is that owner's" wherever it would be suggested again?
2. **Can it be undone, and how is that recorded?** The change log (T-408) is append-only, and its `kind` list is fixed by a CHECK. Adding a kind means rebuilding the table, as m0011 did.
3. **What does the reply show?** The panel needs to say that a suggestion was rejected, and offer to undo it.

## Considered Options

1. **Per address and owner, everywhere.** Rejecting "address S as owner E's" stops suggesting E for S in every transaction. The rejection records the transaction it was made from. It can be withdrawn, and both the rejection and the withdrawal are change-logged.
2. **Per transaction, address and owner.** Rejecting stops only that one suggestion. The same guess from another transaction is offered again.
3. **Per address.** Rejecting stops every suggestion for S, whatever the owner.
4. **Not stored in the user DB:** a per-browser list (local storage). It isn't durable, isn't backed up with the volume, and isn't change-logged.

## Decision Outcome

Chosen option: 1, because a rejection answers the question the heuristic asks ("is S E's?"), and the same co-spend in another transaction asks the same question again.
- **Option 2** would make the user reject the same wrong guess once per transaction, and an address that is co-spent often is exactly the one that comes back most.
- **Option 2** also doesn't match how ownership works: whether S is under the user's keys doesn't change from one transaction to the next.
- **Option 3** throws away a correct candidate when only another one was wrong. In a shared spend, S may well be the other party's.
- **Option 4** fails PLAN §3's "remembered", and would lose the user's answers with the browser profile.

**What a rejection means.** It is a fact about one address, not one transaction. For the user it says "S is not in my wallets": an address is either under the user's keys or not, so the answer holds wherever S is co-spent. For a third party it says "S is not E's", which is just as global. This ADR covers only who controls an address on chain. Who owns funds once they reach an exchange or other custodian is recorded with events (deposits, PLAN §7), not here.

**Stored data** (added to PLAN §2 in this PR):
- **`suggestion_rejection`:** id, `kind`, the address's `script_hex`, the rejected `entity_id`, the `source_txid` it was rejected from, `rejected_at`, and `withdrawn_at` (null while it holds). Every column but `withdrawn_at` is `NOT NULL`.
- **Checks:**
  - `kind IN ('cospend')`
  - `script_hex` takes `address.script_hex`'s format CHECK, with no foreign key, since the address isn't in the user DB
  - `source_txid` takes `event.txid`'s CHECK
  - both times take the app's UTC form, `isoformat(timespec="seconds")`
  - `withdrawn_at` is null or not before `rejected_at`
  - ids are positive (a trigger like m0008's `change_log_ids_are_positive`), so the routes and the id-keyed pages reach every row
- **`entity_id`** is `REFERENCES entity (id) ON DELETE RESTRICT`, like every entity key in m0005.
- **At most one holding rejection** per (kind, script, entity): a partial unique index on the rows whose `withdrawn_at` is null.
- **A rejection names an owner, never an account.** If S is the user's but the suggested account is wrong, the user accepts and picks the right one. Rejecting the user hides every user account for S.
- **The source transaction** records where the answer was given. A rejection stands if a reorg removes it (T-506).

**Never deleted or edited:**
- triggers refuse DELETE, a new row that is already withdrawn, and an UPDATE of anything but `withdrawn_at`
- `withdrawn_at` may only go from null to a value, once
- **REPLACE:** with recursive triggers off, `INSERT OR REPLACE` deletes a conflicting row without firing the DELETE trigger. So a BEFORE INSERT trigger, like m0007's and m0009's `change_log_no_replace`, refuses an insert whose id is taken **or** whose (kind, script, entity) already holds
- **Tests:** every rule above, and every NOT NULL, CHECK, the unique index and the RESTRICT key, gets a `_t408` test that it refuses (both REPLACE forms, and ids of zero and below)

**Undoing:** the user withdraws a rejection, from the suggestion panel or from the list of all rejections (below). The withdrawal sets `withdrawn_at` to the later of the clock and `rejected_at`, so a clock that moved back can't make an undo fail (a test sets the clock back). Rejecting the same owner again later adds a new row.

**Change log:**
- Each rejection and each withdrawal is logged as kind `suggestion_rejection`, origin `user`, with the bare script as its subject (as an `address_tag` row's is). `after` (and `before`, for a withdrawal) holds the rest of the row, so `before` and `after` differ in `withdrawn_at`. The row's `at` is `rejected_at` or `withdrawn_at`.
- Each write and its log row are written in one transaction, so a refused log row undoes the write (a `_t408` test), as for every logged record.
- **History:** an address's change history includes its `suggestion_rejection` rows as well as its `address_tag` rows, so a withdrawn rejection stays visible.
- Adding the kind rebuilds `change_log` as m0011 did, recreating every CHECK and trigger unchanged and copying every row, with the copy checked. The only other rule it adds is that a `suggestion_rejection` row must have origin `user`: a separate table-level CHECK, `CHECK (kind <> 'suggestion_rejection' OR coalesce(origin = 'user', 0))`, so a NULL origin fails it too. A test checks that every other origin is refused for the kind. The existing T-408 and T-504 schema tests rerun against the upgraded DB.
- Later suggestion sources reuse this change-log kind with their own `suggestion_rejection.kind` value.

**Effect on suggestions:**
- `services/` reads the holding rejections for the transaction's unrecorded scripts and passes them to `doxx/cospend.py` as values (doxx stays pure, architecture §2).
- Rejected owners are left out of a suggestion's choices. A suggestion whose every candidate is rejected is still returned, **marked rejected**, with its rejection ids, so the panel can show it with an undo.
- **Bounded** (T-205): the reply's scripts, candidates and rejections count together against one fixed limit. The reply reads at most one row past it, and past the limit it gives the reason instead of a partial list.
- **The list of all rejections:** every holding rejection, with its address, owner and source transaction and an undo, paged by id, with the same limit per page. It needs no transaction loaded, so a rejection whose source a reorg removed stays reachable.
- **Tagging S by hand** as E's, from the graph, withdraws a holding rejection of (S, E) in the same transaction, logged as the user's (a test). So the list never shows "S is not E's" next to a tag saying it is. A rejection never blocks tagging S by hand. If S is recorded another way (an import), S is never suggested again, so its rejection hides nothing, and it stays listed with its undo.
- **Routes (T-105):** scripts, txids and ids travel in POST bodies, never in URLs.

**The guard** (`storage.tags.SuggestionGuard`), inside the write's transaction:
- **Accepting** refuses an owner with a holding rejection for S. A user account counts as the user.
- **Rejecting** first refuses a pair that already holds, with a fixed message. Then it refuses unless S is still an unrecorded input of the source transaction, E is still one of its candidates (counted before rejected owners are left out), and nothing withholds its suggestions. So a stale panel can't store a rejection.
- An undo names the rejection's id and refuses one that no longer holds.

**THREAT_MODEL:** T-408's and T-504's mitigations name rejections as planned (ADR 0047). Their statuses and evidence change with the implementing PR.

### Consequences

- Good: PLAN §3's "rejections are remembered" holds, with one answer per question instead of one per transaction, which matches how ownership works: an address is the user's or not.
- Good: the user's answers are durable, backed up with the volume, change-logged, and can be undone.
- Bad: rebuilding `change_log` to add a kind touches the table T-408 protects. It is m0011's rebuild again, with the same copy check, and the review panel and tripwire look at it.
- Bad: as with every record, an edit made outside the app to a rejection or its log rows isn't detected until the change log has tamper evidence (pending in T-408). Such a rejection only hides suggestions, and it is listed with an undo.
- Bad: a new suggestion source needs a new `kind` value, which means rebuilding `suggestion_rejection` with every rule recreated. This ADR covers co-spend suggestions only.

## References

- PLAN §2 (the data model), §3 ("rejections are remembered"); ADR 0010 (heuristics only suggest); ADR 0038 (which migrations need an ADR)
- THREAT_MODEL T-105 (no sensitive values in URLs), T-205 (bounded replies), T-408 (the append-only change log), T-504 (heuristic misattribution), T-506 (reorgs)
- PR #407 (co-spend suggestions), PR #408 (their panel); migrations m0005 (entity keys) and m0011 (the change-log rebuild pattern)
