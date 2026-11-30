"""Migration 20: the user's block time overrides (PLAN §2, §7 "the user can override them with
exchange-recorded times"; ADR 0046 §6; THREAT_MODEL T-501, T-503).

- `block_time_override` holds the time the user gives a confirmed transaction in place of its block's
  time: the transaction's txid, the block it was set against (a reorg that moves the transaction
  leaves the override for the user to review, never silently applied to another block's time), the
  time itself in the app's UTC form, when it was made, and when it was withdrawn (null while it holds).
  At most one holds per transaction (a partial unique index): changing it withdraws the old one first.
  The two-hour range (ADR 0046 §6) is the storage module's check against the cached block time, and
  the ledger's and the engine's again on every run; the transaction needn't stay cached (a reorg may
  remove it), so the txid has no foreign key.
- Rows are kept as m0017 keeps a doxx override: none is deleted or replaced, none goes in already
  withdrawn, ids start at 1, and an UPDATE may only set `withdrawn_at`, once, from null to a moment not
  before `made_at`. With recursive triggers off, `INSERT OR REPLACE` deletes a conflicting row without
  firing the DELETE trigger, so a BEFORE INSERT trigger refuses an insert whose id is taken or whose
  transaction already holds one.
- The change log already has the kind `override` (m0006): the storage module logs each override and
  withdrawal under it, origin `user`, with the txid as the subject and `what` `block_time`.

ADR 0038: within the data model (PLAN §2 `block_time_override`); a new table, so no row is changed.
"""

SQL = """
CREATE TABLE block_time_override (
    id INTEGER PRIMARY KEY,
    txid TEXT NOT NULL CHECK (length(txid) = 64 AND txid NOT GLOB '*[^0-9a-f]*'),
    blockhash TEXT NOT NULL CHECK (length(blockhash) = 64 AND blockhash NOT GLOB '*[^0-9a-f]*'),
    -- the app's UTC form, isoformat(timespec="seconds"): "2026-11-29T12:00:00+00:00"
    at TEXT NOT NULL CHECK (length(at) = 25 AND at GLOB
        '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]+00:00'),
    made_at TEXT NOT NULL CHECK (length(made_at) = 25 AND made_at GLOB
        '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]+00:00'),
    withdrawn_at TEXT CHECK (withdrawn_at IS NULL OR (length(withdrawn_at) = 25 AND withdrawn_at GLOB
        '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]+00:00'
        AND withdrawn_at >= made_at))
) STRICT;
CREATE UNIQUE INDEX block_time_override_holds_once ON block_time_override (txid)
    WHERE withdrawn_at IS NULL;

CREATE TRIGGER block_time_override_is_kept BEFORE DELETE ON block_time_override
BEGIN SELECT RAISE(ABORT, 'a block time override is never deleted: withdraw it'); END;
CREATE TRIGGER block_time_override_no_replace BEFORE INSERT ON block_time_override
WHEN (NEW.id >= 1 AND EXISTS (SELECT 1 FROM block_time_override WHERE id = NEW.id))
    OR EXISTS (SELECT 1 FROM block_time_override WHERE txid = NEW.txid AND withdrawn_at IS NULL)
BEGIN SELECT RAISE(ABORT, 'a block time override is never replaced'); END;
CREATE TRIGGER block_time_override_starts_holding BEFORE INSERT ON block_time_override
WHEN NEW.withdrawn_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'a block time override starts out holding'); END;
CREATE TRIGGER block_time_override_ids_are_positive AFTER INSERT ON block_time_override
WHEN NEW.id < 1
BEGIN SELECT RAISE(ABORT, 'a block time override id starts at 1'); END;
CREATE TRIGGER block_time_override_only_withdrawn BEFORE UPDATE ON block_time_override
WHEN NEW.id IS NOT OLD.id OR NEW.txid IS NOT OLD.txid OR NEW.blockhash IS NOT OLD.blockhash
    OR NEW.at IS NOT OLD.at OR NEW.made_at IS NOT OLD.made_at
    OR OLD.withdrawn_at IS NOT NULL OR NEW.withdrawn_at IS NULL
BEGIN SELECT RAISE(ABORT, 'a block time override is only ever withdrawn, once'); END;
"""
