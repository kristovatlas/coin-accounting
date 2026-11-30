"""Migration 19: whether a reorged txid touched the user's scripts (architecture §8.4; ADR 0041 §5;
THREAT_MODEL T-207, T-506).

`invalidate_above` queues every txid whose cached rows it deleted: transactions the graph view cached,
strangers' funding transactions, and the ones that paid or spent the user's scripts alike. ADR 0041 §5
sends a reorged-out transaction's links and pool draws to review, and the ledger blocks on them; it
needs to tell a received coin's transaction from the rest, and the activity rows that said so are
gone once the reorg has run. `review_queue.wallet` is 1 for a txid an activity row of one of the
user's scripts named (a coin it received, or one it spent), recorded in the same transaction that
deletes the rows, and 0 otherwise. A txid already queued before this migration gets 0: the run can't
tell where it came from, as before.

ADR 0038: within the data model (architecture §8.4's review queue); no queued txid is deleted or
altered, and the queue refuses at least as much as before.
"""

SQL = """
ALTER TABLE review_queue ADD COLUMN wallet INTEGER NOT NULL DEFAULT 0 CHECK (wallet IN (0, 1));
"""
