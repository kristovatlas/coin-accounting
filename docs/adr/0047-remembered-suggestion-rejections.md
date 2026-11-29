---
status: proposed
date: 2026-11-29
deciders: repository owner (human), drafted by Claude Code
---

# 0047: A rejected suggestion is remembered per address and owner

_This ADR adds a kind of stored data to PLAN §2, which ADR 0038 says needs an ADR: PLAN §3's remembered suggestion rejections (M4). The number 0047 assumes open PRs #362 and #383 keep 0045 and 0046; it is reassigned at merge if needed. Status: proposed. The recommendation below is the drafting agent's, for the owner to decide._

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

**Stored data** (amends PLAN §2):
- **`suggestion_rejection`** (added to PLAN §2 in this PR): id, `kind` (`cospend` only, for now), the address's `script_hex`, the rejected `entity_id`, the `source_txid` it was rejected from, `rejected_at`, and `withdrawn_at` (null while it holds).
- **At most one holding rejection** per (kind, script, entity), enforced by a partial unique index.
- **Rejecting the user** (`entity_id` = the user) rejects all of the user's accounts for S. A per-account rejection isn't needed: the user then picks an account among the rest, or none.

**Undoing:** a rejection is withdrawn, never deleted (`withdrawn_at` is set). This keeps the rule of ADR 0038 that a migration doesn't delete data the user entered, and lets the history show it.

**Change log:**
- Each rejection and each withdrawal is logged as kind `suggestion_rejection`, origin `user`.
- Adding the kind rebuilds the `change_log` table as m0011 did. The rebuild copies every row unchanged, checks that the copy is equal, and recreates the append-only triggers and the `origin` CHECK exactly (T-408, m0010).
- The migration changes no other rule.

**Effect on suggestions:**
- `doxx/cospend.py` takes the holding rejections for the transaction's unrecorded scripts, and leaves the rejected owners out of each suggestion's choices.
- A suggestion whose every candidate is rejected isn't offered.
- The reply lists, per suggestion, which candidates the user rejected (at most one per candidate, so it stays linear in the transaction's size, T-205), so the panel can show them with an undo.
- A rejection never blocks the user from tagging S by hand, and doesn't change anything the user has already tagged.

**The guard** (`storage.tags.SuggestionGuard`): accepting a suggestion also refuses if the chosen owner was rejected for that address since the suggestion was read, inside the write's transaction.

### Consequences

- Good: PLAN §3's "rejections are remembered" holds, with one answer per question instead of one per transaction.
- Good: the user's answers are durable, backed up with the volume, change-logged, and can be undone.
- Bad: rebuilding `change_log` to add a kind is a migration of the table T-408's append-only rule protects. It is the same kind of rebuild m0011 did, with the same copy check, and the review panel and the tripwire look at it.
- Bad: a rejection made from one transaction also hides the owner in a transaction where the evidence is stronger. The panel shows rejected candidates with an undo, so the user can withdraw it there.
- Bad: other suggestion sources (PLAN §3's "a tx that pays the user from a tagged cluster produces a suggested event") will need their own `kind` value and may need other keys. This ADR covers co-spend suggestions only.

## References

- PLAN §2 (the data model), §3 ("rejections are remembered"); ADR 0010 (heuristics only suggest); ADR 0038 (which migrations need an ADR)
- THREAT_MODEL T-205 (bounded replies), T-408 (the append-only change log), T-504 (heuristic misattribution)
- PR #407 (co-spend suggestions), PR #408 (their panel); migration m0011 (the change-log rebuild pattern)
