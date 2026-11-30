"""Migration 14: coin tracing's records (ADR 0041 §1, §4, §5; PLAN §2 `lot_link`; THREAT_MODEL T-408, T-509).

- `tracking_start` holds a self-custody account's tracking start date (ADR 0041 §4): the UTC moment from
  which every coin sent to it from outside is recorded, set by the user, and when the app recorded it
  (`entered_at`, the change log's time for the write). The start is never later than its entry. One row
  per account: a later setting replaces it, never edits it.
- `lot_link` holds a link (ADR 0041 §1): `sats` of an arrival event's lots are on the wallet output
  `txid:vout`, with when the app recorded it and its source (proposed from a record, or the user's own).
  An arrival is an acquisition into a self-custody account or a withdrawal into one. An event's links
  name the outputs of one transaction, each once, and hold no more than the sats that arrived (a buy's or
  withdrawal's less its fee). A link is replaced, never edited.
- Triggers hold those rules as rows go in, keep a linked event an arrival into the same self-custody
  account with sats enough for its links, refuse removing a linked event, and keep an account with
  either record self-custody. What needs the chain (the output is the account's, its value, the two-hour
  allowance) is checked where the chain is (`services/`, the engine).

Every write is change-logged in the same transaction, under the kinds `tracking_start` and `lot_link`
that m0011 added (`storage.tracing`). PLAN §2's whole-wallet FIFO setting isn't built (the engine doesn't
support it yet): its step adds it, under the kind `wallet_fifo`.
"""

SQL = """
CREATE TABLE tracking_start (
    tax_account_id INTEGER PRIMARY KEY REFERENCES tax_account (id) ON DELETE RESTRICT,
    -- both timezone-aware UTC, ISO 8601 ("2025-03-01T12:00:00+00:00")
    start TEXT NOT NULL CHECK (
        length(start) BETWEEN 25 AND 32 AND start GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T*+00:00'
    ),
    entered_at TEXT NOT NULL CHECK (
        length(entered_at) BETWEEN 25 AND 32
        AND entered_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T*+00:00'
    ),
    -- never later than it is entered, to the second (ADR 0041 §4)
    CHECK (substr(start, 1, 19) <= substr(entered_at, 1, 19))
) STRICT;
CREATE TRIGGER tracking_start_of_a_self_custody_account BEFORE INSERT ON tracking_start
WHEN (SELECT kind FROM tax_account WHERE id = NEW.tax_account_id) IS NOT 'self_custody'
BEGIN SELECT RAISE(ABORT, 'only a self-custody account has a tracking start'); END;
CREATE TRIGGER tracking_start_is_replaced_never_edited BEFORE UPDATE ON tracking_start
BEGIN SELECT RAISE(ABORT, 'a tracking start is replaced, never edited'); END;

CREATE TABLE lot_link (
    event_id INTEGER NOT NULL REFERENCES event (id) ON DELETE RESTRICT,
    txid TEXT NOT NULL CHECK (length(txid) = 64 AND txid NOT GLOB '*[^0-9a-f]*'),
    vout INTEGER NOT NULL CHECK (vout BETWEEN 0 AND 4294967295),
    sats INTEGER NOT NULL CHECK (sats BETWEEN 1 AND 2100000000000000),
    linked_at TEXT NOT NULL CHECK (
        length(linked_at) BETWEEN 25 AND 32
        AND linked_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T*+00:00'
    ),
    -- proposed from a record that names the transaction and confirmed, or entered by the user (ADR 0041 §1)
    source TEXT NOT NULL CHECK (source IN ('record', 'user')),
    PRIMARY KEY (event_id, txid, vout)
) STRICT, WITHOUT ROWID;
CREATE TRIGGER lot_link_of_an_arrival_into_a_wallet BEFORE INSERT ON lot_link
WHEN NOT EXISTS (
    SELECT 1 FROM event e JOIN tax_account a
        ON a.id = CASE WHEN e.kind = 'withdrawal' THEN e.to_account_id ELSE e.tax_account_id END
    WHERE e.id = NEW.event_id AND a.kind = 'self_custody'
        AND e.kind IN ('buy', 'p2p_buy', 'income', 'gift_in', 'inherit', 'withdrawal')
)
BEGIN SELECT RAISE(ABORT, 'only an arrival into a self-custody account links an output'); END;
CREATE TRIGGER lot_link_within_the_sats_that_arrived BEFORE INSERT ON lot_link
WHEN NEW.sats + (SELECT coalesce(sum(sats), 0) FROM lot_link WHERE event_id = NEW.event_id)
    > (SELECT sats - fee_sats FROM event WHERE id = NEW.event_id)
BEGIN SELECT RAISE(ABORT, 'the links hold more sats than arrived'); END;
CREATE TRIGGER lot_link_names_one_transaction BEFORE INSERT ON lot_link
WHEN EXISTS (SELECT 1 FROM lot_link WHERE event_id = NEW.event_id AND txid <> NEW.txid)
BEGIN SELECT RAISE(ABORT, 'an event''s links name the outputs of one transaction'); END;
CREATE TRIGGER lot_link_is_replaced_never_edited BEFORE UPDATE ON lot_link
BEGIN SELECT RAISE(ABORT, 'a link is replaced, never edited'); END;
-- a linked event stays an arrival of the same kind into the same wallet, with sats enough for its links
CREATE TRIGGER event_with_links_stays_an_arrival_into_its_wallet
BEFORE UPDATE OF kind, tax_account_id, to_account_id, sats, fee_sats ON event
WHEN EXISTS (SELECT 1 FROM lot_link WHERE event_id = NEW.id) AND (
    NEW.kind NOT IN ('buy', 'p2p_buy', 'income', 'gift_in', 'inherit', 'withdrawal')
    OR (NEW.kind = 'withdrawal') <> (OLD.kind = 'withdrawal')
    OR CASE WHEN NEW.kind = 'withdrawal' THEN NEW.to_account_id ELSE NEW.tax_account_id END
        IS NOT CASE WHEN OLD.kind = 'withdrawal' THEN OLD.to_account_id ELSE OLD.tax_account_id END
    OR (SELECT sum(sats) FROM lot_link WHERE event_id = NEW.id) > NEW.sats - NEW.fee_sats
)
BEGIN SELECT RAISE(ABORT, 'a linked event stays an arrival into its wallet, with its linked sats'); END;
CREATE TRIGGER event_with_links_is_kept BEFORE DELETE ON event
WHEN EXISTS (SELECT 1 FROM lot_link WHERE event_id = OLD.id)
BEGIN SELECT RAISE(ABORT, 'a linked event is kept until its links are removed'); END;
CREATE TRIGGER tax_account_with_tracing_records_stays_self_custody BEFORE UPDATE OF kind ON tax_account
WHEN NEW.kind != 'self_custody' AND (
    EXISTS (SELECT 1 FROM tracking_start WHERE tax_account_id = NEW.id)
    OR EXISTS (
        SELECT 1 FROM lot_link l JOIN event e ON e.id = l.event_id
        WHERE CASE WHEN e.kind = 'withdrawal' THEN e.to_account_id ELSE e.tax_account_id END = NEW.id
    )
)
BEGIN SELECT RAISE(ABORT, 'an account with a tracking start or links stays self-custody'); END;
"""
