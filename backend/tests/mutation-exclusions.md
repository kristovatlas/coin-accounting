# Mutation exclusions

ENGINEERING §3.4: a surviving mutant counts as equivalent only when it is listed here, with the reason no
test can kill it. Each entry gives the code as it stands when the entry is written, the mutant, and the
reason.

## `coinacct/doxx/engine.py`

Both entries come from the manual mutation sample of `doxx/` for M4's close (PR #492). `mutmut` isn't set up yet (#499).

- **E5, `_reuse`:** `next((h for h in best if h[3] != c), None)` → the first of `best`, even when it is `c` itself.
  - **Why it's equivalent:** when `c` is its own best holder, the mutant makes `c` give the entity to itself, at the rank of the tag `c` already holds. `give` never replaces a tag with an equal one, so the result is the same.
- **E7, `_clusters`:** `if len(at) < 2:` → `if len(at) < 1:`.
  - **Why it's equivalent:** a transaction with one address then reaches the join step, but has nothing to join it to (`find` is never called). `_cluster` skips its only address, which is already `reached`. Only the running time changes.
