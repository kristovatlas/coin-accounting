"""Migration 21: the 2025 opening allocation (PLAN §2 `opening_allocation_2025`; ADR 0008 §6; Rev. Proc.
2024-28 §5.02; THREAT_MODEL T-408, T-508, T-509).

- An opening allocation is an `event` row of kind `opening_allocation_2025` (m0011 listed the kind):
  its account, the moment the user attests they made the allocation (`at`), the sats and basis in all
  (`sats`, `usd`). The method they state they used is in `opening_allocation`, one row per opening
  allocation, so the `event` table itself is unchanged. Being an event, it shares the events' ids, so
  its lots' engine ids (`<id>@<n>`) can be named in choices like any other event's lots, and guarded
  alike (`storage.events`).
- `opening_lot` holds its lots, numbered from 1 in the order the user gave them: the sats, the basis
  (exact cents as text), the date the holding period runs from, whether the lot is always long-term (an
  inheritance), and for a gift the date it was received and, where the FMV at the gift was lower than
  the donor's basis, that FMV as the loss basis. The rules the schema can hold are here; that the lots'
  sats and bases add up to the event's, and that a lot's dates and amounts make sense together, are the
  storage module's checks (its rows go in one at a time), and the engine's again on every run.
- One opening allocation per account (a partial unique index): the engine refuses a second.
- The change log already has the kind `event` (m0011): the storage module logs an allocation with its
  lots under it.

ADR 0038: within the data model (PLAN §2 `opening_allocation_2025`): new tables and an index, so no
existing row or column is changed.
"""

SQL = """
CREATE UNIQUE INDEX event_one_opening_per_account ON event (tax_account_id)
    WHERE kind = 'opening_allocation_2025';

-- what the user states of an opening allocation: the method they used
CREATE TABLE opening_allocation (
    event_id INTEGER PRIMARY KEY REFERENCES event (id) ON DELETE RESTRICT,
    method TEXT NOT NULL CHECK (length(method) BETWEEN 1 AND 500)
) STRICT;

CREATE TRIGGER opening_allocation_is_an_openings BEFORE INSERT ON opening_allocation
WHEN (SELECT kind FROM event WHERE id = NEW.event_id) IS NOT 'opening_allocation_2025'
BEGIN SELECT RAISE(ABORT, 'only an opening allocation states a method'); END;
CREATE TRIGGER opening_allocation_stays_its_events BEFORE UPDATE OF event_id ON opening_allocation
BEGIN SELECT RAISE(ABORT, 'a method stays with its opening allocation'); END;
-- an event with an opening allocation's method or lots stays an opening allocation
CREATE TRIGGER event_opening_keeps_its_kind BEFORE UPDATE OF kind ON event
WHEN OLD.kind = 'opening_allocation_2025' AND NEW.kind != OLD.kind
    AND (EXISTS (SELECT 1 FROM opening_allocation WHERE event_id = OLD.id)
        OR EXISTS (SELECT 1 FROM opening_lot WHERE event_id = OLD.id))
BEGIN SELECT RAISE(ABORT, 'an opening allocation stays one while it has a method or lots'); END;

CREATE TABLE opening_lot (
    event_id INTEGER NOT NULL REFERENCES event (id) ON DELETE RESTRICT,
    n INTEGER NOT NULL CHECK (n BETWEEN 1 AND 1000),
    sats INTEGER NOT NULL CHECK (sats BETWEEN 1 AND 2100000000000000),
    -- USD as text, exact cents, never negative
    basis TEXT NOT NULL CHECK (length(basis) BETWEEN 1 AND 24 AND basis GLOB '*[0-9]*'
        AND basis NOT GLOB '*[^0-9.]*'),
    acquired TEXT NOT NULL CHECK (length(acquired) = 10
        AND acquired GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' AND acquired < '2025-01-01'),
    always_long INTEGER NOT NULL DEFAULT 0 CHECK (always_long IN (0, 1)),
    -- a gift: when it was received, and the FMV at the gift where lower than the donor's basis
    received TEXT CHECK (received IS NULL OR (length(received) = 10
        AND received GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
        AND received >= acquired AND received < '2025-01-01')),
    loss_basis TEXT CHECK (loss_basis IS NULL OR (length(loss_basis) BETWEEN 1 AND 24
        AND loss_basis GLOB '*[0-9]*' AND loss_basis NOT GLOB '*[^0-9.]*')),
    CHECK (loss_basis IS NULL OR received IS NOT NULL),
    PRIMARY KEY (event_id, n)
) STRICT;

CREATE TRIGGER opening_lot_is_an_openings BEFORE INSERT ON opening_lot
WHEN (SELECT kind FROM event WHERE id = NEW.event_id) IS NOT 'opening_allocation_2025'
BEGIN SELECT RAISE(ABORT, 'only an opening allocation has opening lots'); END;
CREATE TRIGGER opening_lot_stays_its_events BEFORE UPDATE ON opening_lot
BEGIN SELECT RAISE(ABORT, 'an opening lot is replaced, never changed'); END;
"""
