"""Migration 17: the user's doxx overrides (PLAN §2 `doxx_tag.manual_override`, §5 "manual overrides
persist"; ADR 0010; THREAT_MODEL T-408, T-504, T-505).

- `doxx_override` holds the user's answer about one of their coins and one identity-knowing owner:
  `present` 1 says "this owner can link this coin" (a certain `manual` link, which then propagates),
  0 says "it can't" (the link is removed, and no rule gives it back). It names the coin by its
  outpoint (txid and output index, an index of 32 bits) and the owner by id, with when it was made and
  when it was withdrawn (null while it holds). At most one override holds per coin and owner (a
  partial unique index): changing one's answer withdraws the old one first. The coin needn't be in
  the cache (a reorg may remove it), so the outpoint has no foreign key; the service says when the
  engine couldn't apply one.
- Rows are kept as m0016 keeps a suggestion rejection: none is deleted or replaced, none goes in
  already withdrawn, ids start at 1, and an UPDATE may only set `withdrawn_at`, once, from null to a
  moment not before `made_at`. With recursive triggers off, `INSERT OR REPLACE` deletes a conflicting
  row without firing the DELETE trigger, so a BEFORE INSERT trigger refuses an insert whose id is
  taken or whose (coin, owner) already holds.
- The change log already has the kind `override` (m0006), so it isn't rebuilt: the storage module
  logs each override and withdrawal under it, origin `user`, with the outpoint as the subject.
"""

SQL = """
CREATE TABLE doxx_override (
    id INTEGER PRIMARY KEY,
    txid TEXT NOT NULL CHECK (length(txid) = 64 AND txid NOT GLOB '*[^0-9a-f]*'),
    vout INTEGER NOT NULL CHECK (vout BETWEEN 0 AND 4294967295),
    entity_id INTEGER NOT NULL REFERENCES entity (id) ON DELETE RESTRICT,
    present INTEGER NOT NULL CHECK (present IN (0, 1)),
    -- the app's UTC form, isoformat(timespec="seconds"): "2026-11-29T12:00:00+00:00"
    made_at TEXT NOT NULL CHECK (length(made_at) = 25 AND made_at GLOB
        '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]+00:00'),
    withdrawn_at TEXT CHECK (withdrawn_at IS NULL OR (length(withdrawn_at) = 25 AND withdrawn_at GLOB
        '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]+00:00'
        AND withdrawn_at >= made_at))
) STRICT;
CREATE UNIQUE INDEX doxx_override_holds_once ON doxx_override (txid, vout, entity_id)
    WHERE withdrawn_at IS NULL;

CREATE TRIGGER doxx_override_is_kept BEFORE DELETE ON doxx_override
BEGIN SELECT RAISE(ABORT, 'a doxx override is never deleted: withdraw it'); END;
CREATE TRIGGER doxx_override_no_replace BEFORE INSERT ON doxx_override
WHEN (NEW.id >= 1 AND EXISTS (SELECT 1 FROM doxx_override WHERE id = NEW.id))
    OR EXISTS (
        SELECT 1 FROM doxx_override
        WHERE txid = NEW.txid AND vout = NEW.vout AND entity_id = NEW.entity_id AND withdrawn_at IS NULL
    )
BEGIN SELECT RAISE(ABORT, 'a doxx override is never replaced'); END;
CREATE TRIGGER doxx_override_starts_holding BEFORE INSERT ON doxx_override
WHEN NEW.withdrawn_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'a doxx override starts out holding'); END;
CREATE TRIGGER doxx_override_ids_are_positive AFTER INSERT ON doxx_override
WHEN NEW.id < 1
BEGIN SELECT RAISE(ABORT, 'a doxx override id starts at 1'); END;
CREATE TRIGGER doxx_override_only_withdrawn BEFORE UPDATE ON doxx_override
WHEN NEW.id IS NOT OLD.id OR NEW.txid IS NOT OLD.txid OR NEW.vout IS NOT OLD.vout
    OR NEW.entity_id IS NOT OLD.entity_id OR NEW.present IS NOT OLD.present
    OR NEW.made_at IS NOT OLD.made_at
    OR OLD.withdrawn_at IS NOT NULL OR NEW.withdrawn_at IS NULL
BEGIN SELECT RAISE(ABORT, 'a doxx override is only ever withdrawn, once'); END;
"""
