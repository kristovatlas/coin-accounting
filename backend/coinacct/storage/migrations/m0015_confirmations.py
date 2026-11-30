"""Migration 15: the confirmation threshold's setting (PLAN §2, §7; THREAT_MODEL T-207, T-503, T-506).

m0012's CHECK lists the settings there are, and SQLite can't change a CHECK in place, so this step
rebuilds `setting` with `confirmations` added, keeping every stored row. `confirmations` is how many
blocks a transaction needs before the ledger treats what it names as final (T-207): a whole number
from 1 to 100, stored as its decimal digits, with no leading zero. A setting without a row still has
its default (`storage.settings`, 6). The value's CHECK only bounds what a row can hold; the module
checks it again when read (T-408).

As in m0012, a change isn't in the change log, whose kinds PLAN §2 lists; tax-affecting settings are
embedded in each report and its input hash instead (PLAN §8, T-503).
"""

SQL = """
CREATE TABLE setting_m0015 (
    key TEXT PRIMARY KEY CHECK (key IN ('time_zone', 'confirmations')),
    value TEXT NOT NULL CHECK (
        length(value) BETWEEN 1 AND 64
        AND (key <> 'confirmations' OR value GLOB '[1-9]' OR value GLOB '[1-9][0-9]' OR value = '100')
    )
) STRICT;
INSERT INTO setting_m0015 (key, value) SELECT key, value FROM setting;
DROP TABLE setting;
ALTER TABLE setting_m0015 RENAME TO setting;
"""
