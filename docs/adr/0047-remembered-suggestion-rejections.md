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
- **Option 3** throws away a correct candidate when only another one was wrong. In a shared spend, S may well be the other party's.
- **Option 4** fails PLAN §3's "remembered", and would lose the user's answers with the browser profile.

**Stored data** (added to PLAN §2 in this PR):
- **`suggestion_rejection`:** every column is `NOT NULL` except `withdrawn_at`, since a CHECK, a foreign key and a unique index all let NULL through (with a NULL-refusal test for each column). The columns are id, `kind`, the address's `script_hex`, the rejected `entity_id`, the `source_txid` it was rejected from, `rejected_at`, and `withdrawn_at` (null while it holds). `kind` is `cospend` for now, enforced by `CHECK (kind IN ('cospend'))`.
- **`entity_id`** is `REFERENCES entity (id) ON DELETE RESTRICT`, like every entity key in m0005: an entity with rejections can't be deleted, never cascading into the user's answers. This counts withdrawn rows too, so an entity that was ever rejected is kept; that is intended, since its rows are history. No path deletes an entity today.
- **`script_hex`** has the same format CHECK as `address.script_hex`, and no foreign key: a rejection is made for an address the user DB doesn't hold, and it outlives a later tag (withdrawn rows stay, and so does a holding rejection of another owner, listed as history). **`source_txid`** has `event.txid`'s CHECK: 64 lowercase hex characters.
- **Times:** `rejected_at` and `withdrawn_at` are the app's UTC form, `isoformat(timespec="seconds")` (as `storage/change_log` writes `at`), and a CHECK fixes it with a full GLOB, `'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]+00:00'`. So comparing them as text orders them correctly. The GLOB fixes the shape, not the ranges; the app's own `isoformat` output is the only writer.
- **At most one holding rejection** per (kind, script, entity), enforced by a partial unique index on the rows whose `withdrawn_at` is null.
- **A rejection names an owner, never an account.** If S is the user's but the suggested account is wrong, the user accepts and picks another of the user's self-custody accounts (an address the user owns always names exactly one, m0005). Rejecting the user hides every user account for S.
- **The source transaction** is a record of where the answer was given. A rejection stands if a reorg removes that transaction (T-506): it answers a question about S and E, not about the transaction.

**Schema rules** (the migration adds them, each with a `_t408` test that it refuses):
- a trigger refusing DELETE on `suggestion_rejection`
- a new row starts holding: a BEFORE INSERT trigger refuses `NEW.withdrawn_at IS NOT NULL`, so a withdrawal is always an UPDATE with its own change-log row
- no trigger on `suggestion_rejection` reads `change_log`: SQLite re-checks every trigger when a later rebuild renames the log (m0011's pattern), so a cross-table trigger would make that rebuild fail. The link between a rejection and its log rows is checked when the DB opens instead (below)
- ids are positive: a trigger like m0008's `change_log_ids_are_positive` refuses an `id` below 1, so no row escapes the next rule
- `suggestion_rejection_no_replace`, a BEFORE INSERT trigger like m0007's and m0009's `change_log_no_replace`: with recursive triggers off, `INSERT OR REPLACE` and `REPLACE` delete the old row without firing a DELETE trigger. It refuses an insert whose `NEW.id` (only when `NEW.id >= 1`, as m0009 learned) is already taken, or whose (kind, script, entity) already holds. Both REPLACE forms get a test, and so do ids of zero and below.
- a trigger refusing an UPDATE of any column but `withdrawn_at`
- `withdrawn_at` may only go from null to a value, once: a trigger refuses clearing or re-dating it
- a CHECK that `withdrawn_at` is null or not before `rejected_at`; both times are set by the app, never taken from the request. A withdrawal's time is the later of the clock and `rejected_at`, so a clock that moved back can't make an undo, a tag or an import fail (a test sets the clock back). The withdrawal's change-log row takes the same time as its `at`, a rejection's row takes `rejected_at`, and the history orders by log id

**Checked on open** (T-408), next to `PRAGMA integrity_check`: every `suggestion_rejection` row must match its change-log rows exactly. Its rejection row has `subject` equal to the script, and every field of `after` (`id`, kind, entity, `source_txid`, `rejected_at`, `withdrawn_at` null) equal to the stored row's, with `at` equal to `rejected_at`. A withdrawn row also has exactly one withdrawal row, whose `before` equals the rejection and whose `after` equals the stored row, with `at` equal to `withdrawn_at`. A holding row has no withdrawal row. Any mismatch, a missing row or an extra one refuses the DB as damaged, as an integrity failure does. One pass over the user's own rejections bounds the work. Tests cover each mismatched field, a missing row, an extra row, and a valid history that opens.

**Undoing:** a rejection is withdrawn, never deleted. Rejecting the same owner again later adds a new row. The history shows every rejection and withdrawal.

**Change log:**
- Each rejection and each withdrawal is logged as kind `suggestion_rejection`. Its subject is the bare script, as an `address_tag` row's is, so it always fits m0011's 20,000-character subject CHECK. `after` (and `before`, for a withdrawal) holds the rejection's whole row except the script, which is the subject: `id`, kind, entity, `source_txid`, `rejected_at` and `withdrawn_at`. A withdrawal's `before` has `withdrawn_at` null and its `after` has the time, so the two always differ; a test checks that a withdrawal writes exactly one row, with `before` unlike `after`. Later suggestion sources use the same change-log kind with their own `suggestion_rejection.kind` value, and need no further rebuild.
- Adding the kind rebuilds `change_log` as m0011 did. The rebuild recreates every CHECK, trigger and index of m0011's `change_log` unchanged, and adds only the new kind and its origin rules (below): the `at`, `subject`, `before` and `after` CHECKs, the rule that `heuristic` is allowed only on `tx_flag` (T-504), and the triggers `change_log_is_append_only_update`, `change_log_is_append_only_delete`, `change_log_no_replace`, `change_log_ids_are_positive` and `change_log_names_its_origin` (T-408). It copies every row and checks the copy is equal.
- **Origin:** a rejection is always the user's. A withdrawal takes the origin of the write that made it: `user` for an undo or a tag from the graph, and `import`, `descriptor` or `discovery` when one of those records S as E (below). The origin CHECK adds, for `kind = 'suggestion_rejection'`, that `origin IS NOT NULL` and the row is one of:
  - a rejection: `before IS NULL`, `origin = 'user'`, `json_type(after, '$.id')` and `json_type(after, '$.entity_id')` are `'integer'`, `$.kind`, `$.source_txid` and `$.rejected_at` are `'text'`, and `json_type(after, '$.withdrawn_at') = 'null'`
  - a withdrawal: `before IS NOT NULL`, `$.id` is `'integer'` in both, `$.id`, `$.kind`, `$.entity_id`, `$.source_txid` and `$.rejected_at` are equal in `before` and `after`, `json_type(before, '$.withdrawn_at') = 'null'`, `json_type(after, '$.withdrawn_at') = 'text'`, and `origin NOT IN ('heuristic', 'suggestion')`

  `json_type` is NULL for a missing key, so a key must be present with the right JSON type, not merely absent. A SQLite CHECK passes when its expression is NULL, so the clause is wrapped as `coalesce(..., 0)`: a missing key or a NULL `before` makes it false, never NULL. It is a **separate table-level CHECK**, `CHECK (kind <> 'suggestion_rejection' OR coalesce(..., 0))`, outside m0011's `origin IS NULL OR (...)` group (which rows from before m0010 need), so a NULL origin can't short-circuit it. Since `change_log_names_its_origin` refuses a NULL origin first, a test also checks the CHECK itself: on a scratch table with the same CHECK and no triggers.

  It keeps m0010's rule that `heuristic` is allowed only on `tx_flag`. Each case gets a `_t504` refusal test, and so do a missing or unequal `kind`, `entity_id`, `source_txid` or `rejected_at`, a non-null `before` on a rejection, a NULL `before` on a withdrawal, a missing or non-integer `$.id` in either document, a missing `withdrawn_at` key, and a NULL origin. The origin rule makes the DB refuse more, never less; apart from it, the rebuild accepts only the new kind.
- The migration's tests rerun the existing T-408 and T-504 schema tests against the upgraded DB, as m0011's `test_the_upgrade_keeps_every_change_log_row_and_its_rules_t408` does.

**Effect on suggestions:**
- `services/` reads the holding rejections for the transaction's unrecorded scripts through `storage/`, and passes them to `doxx/cospend.py` as values (doxx stays a pure engine, architecture §2).
- Rejected owners are left out of a suggestion's choices. A suggestion whose every candidate is rejected is still returned, **marked rejected**, so the panel can show it with an undo.
- **Bounded:** the reply lists the holding rejections once, as a flat list of (rejection id, script, entity), not per suggestion, and only those whose entity is a candidate in this transaction. Candidates are counted before rejected owners are left out. Its length is at most the number of rejections the user made for those scripts. **One cap bounds the whole reply** (T-205): the unrecorded scripts, the candidates and the rejection entries together count against a fixed limit (`MAX_PARENTS`, 2500, reused as a number: it doesn't bound a transaction's inputs by itself). Past it, the reply returns no suggestions and gives the reason, rather than returning part of them. That is intended: the per-address and global lists keep every rejection reachable. Tests sit at the cap and one past it.
- **Elsewhere:** an address's holding rejections are also listed, with a withdraw action, page by page in id order (keyed: a request names the last id it saw, and a reply returns its last id, so a withdrawal never makes the next page skip a row; a test checks it), in the graph's output panel (`OutputPanel`), which opens any output and already tags addresses the user DB doesn't hold. A co-spent input is an output of the transaction it spends, so its address opens there. Each page has a fixed cap, so every holding rejection is reachable however many there are. That address's history reads both its `address_tag` and its `suggestion_rejection` rows. So a rejection stays reachable past the per-transaction cap, or where it isn't a candidate.
- **Everywhere:** a list of every holding rejection, paged the same way, with its script, owner, source transaction and an undo, opens from the graph view without loading any transaction. A rejection whose source a reorg removed, and whose script no loaded transaction shows, stays reachable there.
- **Undo names the row:** a withdrawal names the rejection's id and refuses if that row no longer holds, so a stale panel can't withdraw a later rejection of the same pair.
- **Routes (T-105):** reject takes the script, txid and entity, the per-address list the script and the last id seen, and the global list the last id seen, each in a POST body, never in a URL; a route test checks each page's cap; withdraw takes only the rejection's id, also in a POST body.
- A rejection never blocks the user from tagging S by hand. **Every write that records S as E's** (a tag from the graph, an address or descriptor import, and descriptor window growth, `storage.accounts.extend_descriptor`, each with a test) withdraws a holding rejection of (S, E) in the same transaction, logged with that write's origin (a write naming one of the user's accounts withdraws a rejection of the user), so the DB never holds both answers at once. A rejection doesn't change anything the user has already tagged.

**The guard** (`storage.tags.SuggestionGuard`), inside the write's transaction:
- **Accepting** a suggestion also refuses if a holding rejection exists for (kind, S, chosen owner) at write time. A pick of one of the user's accounts is checked against a rejection of the user.
- **Rejecting** runs the same guard as accepting: S must still be an unrecorded input of the source transaction, E must still be one of its candidates, and nothing that withholds its suggestions may hold (the mixing flag, the review queue, an unknown block). The stored `source_txid` is the transaction the guard checked. A rejection from a stale panel is refused, so it can't hide a suggestion it was never shown. Rejecting a pair that already holds is refused by the guard with a fixed message, never left to the unique index; a route test checks it.

**THREAT_MODEL:** T-408's and T-504's mitigations name rejections as planned (ADR 0047) in this PR. Their statuses and evidence change with the implementing PR.

### Consequences

- Good: PLAN §3's "rejections are remembered" holds, with one answer per question instead of one per transaction.
- Good: the user's answers are durable, backed up with the volume, change-logged, and can be undone. Every holding rejection stays visible where it applies.
- Bad: rebuilding `change_log` to add a kind is a migration of the table T-408's append-only rule protects. It is the same kind of rebuild m0011 did, with every rule named above and the same copy check, and the review panel and the tripwire look at it.
- Bad: a rejection made from one transaction also hides the owner in a transaction where the evidence is stronger. The panel shows the rejected suggestion there with an undo, and the address lists it too, so the user can withdraw it.
- Bad: other suggestion sources (PLAN §3's suggested events) will need their own `suggestion_rejection.kind` value and may need other keys. That changes the table's `kind` CHECK, not the change log; SQLite can't alter a CHECK, so it rebuilds `suggestion_rejection` as m0011 rebuilt the log, every rule recreated and the copy checked. This ADR covers co-spend suggestions only.

## References

- PLAN §2 (the data model), §3 ("rejections are remembered"); ADR 0010 (heuristics only suggest); ADR 0038 (which migrations need an ADR)
- THREAT_MODEL T-105 (no sensitive values in URLs), T-205 (bounded replies), T-408 (the append-only change log), T-504 (heuristic misattribution), T-506 (reorgs)
- PR #407 (co-spend suggestions), PR #408 (their panel); migrations m0005 (entity keys) and m0011 (the change-log rebuild pattern)
