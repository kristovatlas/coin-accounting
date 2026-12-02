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

None of these signature checks was built (#15). What `scripts/toolchain.py` does:

- Each download is checked against the SHA-256 or sha512 committed in `scripts/toolchain.lock` before it is unpacked. For Node and `bitcoind`, that hash matched the publisher's checksum file (`SHASUMS256.txt`, `SHA256SUMS`) when the version was pinned. For pnpm, it is the npm registry's own `integrity` value: there is no separate checksum file.
- The installed tree's digest is recorded at install time, in `.installed.json`. It is checked again before each install target runs, and by the regtest harness before each run that uses `bitcoind`. That catches accidental or partial changes. It doesn't catch a local attacker who rewrites both the files and the marker (T-603, R-6).

So the control in force is a hash pin, trusted on first use. The documents claim more than that: ENGINEERING §2.1 and §2.3, THREAT_MODEL T-603, DEPENDENCIES' toolchain table, and PLAN's M0.2 list.

These tools run only on development machines and in CI (architecture §9), and none of them ships. But Node and pnpm build the frontend bundle the app serves, so they write a shipped artifact. The shipped app never downloads, installs or verifies the Bitcoin Core binary. The user runs their own node, and the app connects to it over loopback RPC (architecture §1, §5 F2), where it checks the node's version and configuration, never its binary. The owner's position (2026-12-01, #15): users check their own Bitcoin Core download as they see fit, and the app should not try to verify the binary itself.

## Considered Options

1. **Build the signature checks before v1:** a pinned keyring for Node's release keys, the `guix.sigs` builder keys with a threshold, and npm registry signature and provenance verification. Rejected for now: it means managing keyrings before v1, for tools that run only at development time (though Node and pnpm build the shipped bundle).
2. **Ship v1 with the hash pins, and make the documents say so.** The signature checks are deferred past v1.
3. **Drop the signature checks altogether.** Rejected: they are still wanted after v1, so #15 stays open.

## Decision Outcome

Chosen option: **2** (the owner, 2026-12-01: "hash pin without sig check is fine for v1").

- ENGINEERING §2.1 and §2.3, THREAT_MODEL T-603, DEPENDENCIES and PLAN describe each of the three downloads as hash-pinned and trusted on first use, with no signature check: against the publisher's checksum file for Node and `bitcoind`, and the npm registry's integrity value for pnpm.
- #15 stays open, for after v1.
- Nothing changes for the shipped app. It still never verifies the user's Bitcoin Core binary.

### Consequences

- Good: the documents match what runs, and v1 isn't held up by keyring management for tools that run only at development time.
- Bad: a compromised release server or checksum file at the time a version is pinned isn't caught, where a signature or provenance check would have caught it. The exposure recurs at every re-pin (a Node LTS update, a new `bitcoind` version) until #15 is done. A tampered `bitcoind`, Node or pnpm is native code that runs as the developer wherever its targets run. On a development machine it can change the checkout, including code that ships, and use the owner's credentials: this is R-6's compromised development tool (ADR 0017). In CI, `contents: read` and the absence of secrets limit it. Node and pnpm also build the frontend bundle the app serves, so a tampered one could reach the user's data through it. What limits the exposure at a re-pin is the human's review of the lock diff (ENGINEERING §2.4) and `scripts/toolchain.lock`'s stated rule that a version is at least 7 days old when pinned. No check enforces that age, and neither control checks a checksum file's authenticity.

THREAT_MODEL records the remaining risk as accepted risk R-16.

## References

- ENGINEERING §2.1, §2.3; THREAT_MODEL T-603, R-6; DEPENDENCIES' toolchain table; PLAN M0.2; architecture §1, §5 (F2), §9
- #15 (found in PR #7's review panel, round 1)
