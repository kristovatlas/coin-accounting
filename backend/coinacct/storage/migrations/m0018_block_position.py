"""Migration 18: a cached transaction's position in its block (ADR 0046 §5, ADR 0041 §4, §5; PLAN §1's
chain cache; THREAT_MODEL T-207, T-208).

ADR 0041 §4 orders chain events by block height, then the transaction's position in its block, "stored
with each cached transaction"; ADR 0046 §5 has this migration add it. `tx_cache.position` is the index
of the transaction in its block's transaction list (0 is the coinbase), or NULL until a sync has asked
the node for it (`services.named_txs`). The cache's rule that a row is written once holds for it:
`storage.chain_cache.put_position` sets it from NULL once and refuses another value, and a reorg's
`invalidate_above` removes the row with its position, as before. The column is derived chain data the
node can give again (ADR 0038: within the data model, nothing deleted or altered).
"""

SQL = """
ALTER TABLE tx_cache ADD COLUMN position INTEGER CHECK (position IS NULL OR position BETWEEN 0 AND 99999);
"""
