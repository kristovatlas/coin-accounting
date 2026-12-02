---
status: proposed
date: 2026-12-01
deciders: repository owner (human), drafted by Claude Code
---

# 0051: Hash-pinned toolchain downloads, without signature checks, for v1

## Context and Problem Statement

ENGINEERING §2.3 says three development downloads get more than a hash check:

- **Node.js:** `SHASUMS256.txt` verified against the Node release keys (the `.asc` signature).
- **`bitcoind`**, used only for regtest tests: `SHA256SUMS` plus a threshold of builder signatures from pinned `guix.sigs` keys.
- **pnpm:** the npm registry's signature and provenance attestation, listed for M0.2.

None of these signature checks was built (#15). `scripts/toolchain.py` checks each download against the SHA-256 or sha512 committed in `scripts/toolchain.lock`. That hash was checked against the publisher's checksum file when the version was pinned, and every later install, and every installed file before each use, is checked against it. So the control in force is a hash pin, trusted on first use against the publisher's checksum file. The documents claim more than that.

These are development and CI tools only. The shipped app never downloads, installs or checks Bitcoin Core: the user runs their own node, and the app connects to whatever node it is pointed at (architecture §3). The owner's position (2026-12-01, #15): users check their own Bitcoin Core download as they see fit, and the app should not try to check the node itself.

## Considered Options

1. **Build the signature checks before v1:** a pinned keyring for Node's release keys, the `guix.sigs` builder keys with a threshold, and npm registry signature and provenance verification.
2. **Ship v1 with the hash pins, and make the documents say so.** The signature checks are deferred past v1.
3. **Drop the signature checks altogether.**

## Decision Outcome

Chosen option: **2** (the owner, 2026-12-01: "hash pin without sig check is fine for v1").

- ENGINEERING §2.3, THREAT_MODEL T-603 and DEPENDENCIES describe each of the three downloads as hash-pinned, trusted on first use against the publisher's checksum file, with no signature check.
- #15 stays open, for after v1.
- Nothing changes for the shipped app. It still never checks the user's Bitcoin Core binary (architecture §3).

### Consequences

- Good: the documents match what runs, and v1 isn't held up by keyring management for tools that never ship.
- Bad: a release-server or checksum-file compromise at the moment a version was pinned would not have been caught by a signature. A later tampered download is still caught by the committed hash. The risk is to development machines and CI, not to users' data. ENGINEERING §2.4's review of each version bump, and its cooldown, still apply.

## References

- ENGINEERING §2.3; THREAT_MODEL T-603; DEPENDENCIES' toolchain table; architecture §3
- #15 (found in PR #7's review panel, round 1)
