"""Migration 16: remembered suggestion rejections (ADR 0047; PLAN §2 `suggestion_rejection`, §3's
"rejections are remembered"; THREAT_MODEL T-408, T-504).

- `suggestion_rejection` holds the user's answer "this address is not that owner's": a suggestion's
  `kind` (`cospend` for now), the address's script, the rejected entity, the transaction it was
  rejected from, when, and when it was withdrawn (null while it holds). At most one rejection holds
  per kind, script and entity (a partial unique index). A rejection names an owner, never an account,
  and the address needn't be in the user DB (it is one the user DB doesn't hold), so the script has
  `address.script_hex`'s format CHECK and no foreign key. Triggers keep every row: none is deleted or
  replaced, none goes in already withdrawn, and an UPDATE may only set `withdrawn_at`, once, from null
  to a moment not before `rejected_at`. With recursive triggers off, `INSERT OR REPLACE` deletes a
  conflicting row without firing the DELETE trigger, so a BEFORE INSERT trigger refuses an insert whose
  id is taken or whose (kind, script, entity) already holds, as m0009 does for the change log. Ids
  start at 1 (an AFTER INSERT trigger, like m0008's), so the id-keyed pages and routes reach every row.
- The change log gains the kind `suggestion_rejection`, whose rows must have origin `user` (a
  table-level CHECK, so a NULL origin fails it too). SQLite can't change a CHECK in place, so the log is
  rebuilt as m0011 rebuilt it: a new table with the same columns and every rule of the old one, the
  rows copied with their ids and the copy checked, the old one dropped, the new one renamed, and
  m0011's triggers recreated unchanged. Every value is kept (ADR 0038), and the rules together refuse
  as much as before, plus nothing but the new kind.
"""

SQL = """
CREATE TABLE change_log_m0016 (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL CHECK (length(at) BETWEEN 20 AND 40),
    kind TEXT NOT NULL CHECK (kind IN (
        'address_tag', 'tx_flag', 'event', 'identification',
        'override', 'lot_link', 'tracking_start', 'wallet_fifo', 'suggestion_rejection'
    )),
    subject TEXT NOT NULL CHECK (length(subject) BETWEEN 1 AND 20000),
    before TEXT CHECK (before IS NULL OR json_valid(before)),
    after TEXT NOT NULL CHECK (json_valid(after)),
    origin TEXT CHECK (
        origin IS NULL OR (
            origin IN ('user', 'import', 'descriptor', 'discovery', 'heuristic', 'suggestion')
            AND (origin <> 'heuristic' OR kind = 'tx_flag')
        )
    ),
    -- a rejection and its withdrawal are always the user's (ADR 0047); coalesce: a NULL origin fails too
    CONSTRAINT suggestion_rejection_is_the_users CHECK (
        kind <> 'suggestion_rejection' OR coalesce(origin = 'user', 0)
    )
) STRICT;
INSERT INTO change_log_m0016 (id, at, kind, subject, before, after, origin)
    SELECT id, at, kind, subject, before, after, origin FROM change_log ORDER BY id;
CREATE TEMP TABLE m0016_check (
    copied INTEGER NOT NULL CONSTRAINT change_log_copied_whole CHECK (copied = 1)
);
INSERT INTO m0016_check SELECT
    (SELECT count(*) FROM change_log) = (SELECT count(*) FROM change_log_m0016)
    AND NOT EXISTS (
        SELECT id, at, kind, subject, before, after, origin FROM change_log
        EXCEPT SELECT id, at, kind, subject, before, after, origin FROM change_log_m0016
    );
DROP TABLE m0016_check;
DROP TABLE change_log;
ALTER TABLE change_log_m0016 RENAME TO change_log;

CREATE TRIGGER change_log_is_append_only_update BEFORE UPDATE ON change_log
BEGIN
    SELECT RAISE(ABORT, 'the change log is append-only');
END;
CREATE TRIGGER change_log_is_append_only_delete BEFORE DELETE ON change_log
BEGIN
    SELECT RAISE(ABORT, 'the change log is append-only');
END;
CREATE TRIGGER change_log_no_replace BEFORE INSERT ON change_log
WHEN NEW.id >= 1 AND EXISTS (SELECT 1 FROM change_log WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'the change log is append-only'); END;
CREATE TRIGGER change_log_ids_are_positive AFTER INSERT ON change_log
WHEN NEW.id < 1
BEGIN SELECT RAISE(ABORT, 'the change log is append-only'); END;
CREATE TRIGGER change_log_names_its_origin BEFORE INSERT ON change_log
WHEN NEW.origin IS NULL
BEGIN SELECT RAISE(ABORT, 'a change-log row names its origin'); END;

CREATE TABLE suggestion_rejection (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('cospend')),
    -- address.script_hex's format; no foreign key: the address is one the user DB doesn't hold
    script_hex TEXT NOT NULL CHECK (length(script_hex) BETWEEN 2 AND 20000
        AND length(script_hex) % 2 = 0 AND script_hex NOT GLOB '*[^0-9a-f]*'),
    entity_id INTEGER NOT NULL REFERENCES entity (id) ON DELETE RESTRICT,
    source_txid TEXT NOT NULL CHECK (length(source_txid) = 64 AND source_txid NOT GLOB '*[^0-9a-f]*'),
    -- the app's UTC form, isoformat(timespec="seconds"): "2026-11-29T12:00:00+00:00"
    rejected_at TEXT NOT NULL CHECK (length(rejected_at) = 25 AND rejected_at GLOB
        '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]+00:00'),
    withdrawn_at TEXT CHECK (withdrawn_at IS NULL OR (length(withdrawn_at) = 25 AND withdrawn_at GLOB
        '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]+00:00'
        AND withdrawn_at >= rejected_at))
) STRICT;
CREATE UNIQUE INDEX suggestion_rejection_holds_once ON suggestion_rejection (kind, script_hex, entity_id)
    WHERE withdrawn_at IS NULL;

CREATE TRIGGER suggestion_rejection_is_kept BEFORE DELETE ON suggestion_rejection
BEGIN SELECT RAISE(ABORT, 'a suggestion rejection is never deleted: withdraw it'); END;
CREATE TRIGGER suggestion_rejection_no_replace BEFORE INSERT ON suggestion_rejection
WHEN (NEW.id >= 1 AND EXISTS (SELECT 1 FROM suggestion_rejection WHERE id = NEW.id))
    OR EXISTS (
        SELECT 1 FROM suggestion_rejection
        WHERE kind = NEW.kind AND script_hex = NEW.script_hex AND entity_id = NEW.entity_id
            AND withdrawn_at IS NULL
    )
BEGIN SELECT RAISE(ABORT, 'a suggestion rejection is never replaced'); END;
CREATE TRIGGER suggestion_rejection_starts_holding BEFORE INSERT ON suggestion_rejection
WHEN NEW.withdrawn_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'a suggestion rejection starts out holding'); END;
CREATE TRIGGER suggestion_rejection_ids_are_positive AFTER INSERT ON suggestion_rejection
WHEN NEW.id < 1
BEGIN SELECT RAISE(ABORT, 'a suggestion rejection id starts at 1'); END;
CREATE TRIGGER suggestion_rejection_only_withdrawn BEFORE UPDATE ON suggestion_rejection
WHEN NEW.id IS NOT OLD.id OR NEW.kind IS NOT OLD.kind OR NEW.script_hex IS NOT OLD.script_hex
    OR NEW.entity_id IS NOT OLD.entity_id OR NEW.source_txid IS NOT OLD.source_txid
    OR NEW.rejected_at IS NOT OLD.rejected_at
    OR OLD.withdrawn_at IS NOT NULL OR NEW.withdrawn_at IS NULL
BEGIN SELECT RAISE(ABORT, 'a suggestion rejection is only ever withdrawn, once'); END;
"""
