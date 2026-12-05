"""Migration 22: the price proxy's setting (PLAN §2 `settings`: "time zone, proxy, confirmation threshold";
PLAN §6; ADR 0039; THREAT_MODEL T-302, T-408, T-503).

m0015's CHECK lists the settings there are, and SQLite can't change a CHECK in place, so this step
rebuilds `setting` with `price_proxy` added, keeping every stored row and every rule m0015's CHECK
had. `price_proxy` is how a price refresh reaches the sources (ADR 0039: "the first run asks the user
to choose proxy or direct"): `direct`, or `socks5://<loopback address>:<port>`. Without a row the user
hasn't chosen yet, and no refresh runs. The value's CHECK only bounds what a row can hold; the module
checks it again when read (T-408).

As in m0012, a change isn't in the change log, whose kinds PLAN §2 lists. The proxy doesn't affect any
tax figure, so no report embeds it.

ADR 0038: within the data model (PLAN §2 `settings` names the proxy); a rebuild that keeps every value,
and the rules together refuse at least as much as before (m0015's CHECK, recreated unchanged, plus one
for the new key).
"""

SQL = """
CREATE TABLE setting_m0022 (
    key TEXT PRIMARY KEY CHECK (key IN ('time_zone', 'confirmations', 'price_proxy')),
    value TEXT NOT NULL CHECK (
        length(value) BETWEEN 1 AND 64
        AND (key <> 'confirmations' OR value GLOB '[1-9]' OR value GLOB '[1-9][0-9]' OR value = '100')
        AND (key <> 'price_proxy' OR value = 'direct' OR value GLOB 'socks5://?*:[1-9]*')
    )
) STRICT;
INSERT INTO setting_m0022 (key, value) SELECT key, value FROM setting;
DROP TABLE setting;
ALTER TABLE setting_m0022 RENAME TO setting;
"""
