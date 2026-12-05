---
status: accepted
amends: 0036
date: 2026-12-04
deciders: repository owner (human), drafted by Claude Code
architecture_sha256: 7078a494aff1314eab718f34c2fe07a8e77ad6e506a9c3fb4137cd228258a9c9
---

# 0053: M1 perf check: scan range and timeout sizes, window cap kept

_This ADR records the sizes M1's mainnet perf check chose, and amends ADR 0036 §6, which called the window cap at index 10,000 provisional until that check. The architecture text moves to 0.2.11 (§8.2 only), and its new SHA-256 is recorded above (ADR 0014)._

## Context and Problem Statement

PLAN §1 left the scan range size, the window size and the activity budget to M1's mainnet perf check, and ADR 0036 §6 called the window cap at index 10,000 provisional until then. The owner ran the check on 2026-12-04 (Bitcoin Core 31.1, its data directory on a USB hard drive). The figures are in PLAN §1, "Perf check (M1)". What they show:
- `scanblocks` takes about 7–10 ms per block whatever the number of scripts: it is disk-bound, about one seek per block on a hard drive.
- A 50,000-block range, the planned default, took 376–412 s, past the RPC client's 120 s per-operation timeout. A first sync could never finish on a hard drive.
- A 10,000-index window cost about the same scan time as a 100-index one, and false positives were cheap. Reading the 1,000-block activity budget on the high-volume script (10,223 candidate blocks) took 69 s, in calls of at most 200 blocks.

## Considered Options

1. Keep 50,000-block ranges and raise every call's timeout.
2. Shorter ranges, and a long timeout for `scanblocks start` alone.

## Decision Outcome

Chosen option 2 (the owner chose these sizes on 2026-12-04, and accepts this ADR before the PR that adopts it lands), because only `scanblocks start` covers a whole range in one call; `getdescriptoractivity` reads at most `ACTIVITY_BLOCKS` (200) blocks per call, about 14–20 s at the measured 0.07–0.10 s per block, well inside 120 s, and every other call is small.
- **Scan ranges** are 10,000 blocks (`chain/scans.RANGE_BLOCKS`), about 70 s each on a hard drive.
- **`scanblocks start`** gets a 15-minute socket timeout (`chain/scans.SCAN_SECONDS`, 900 s: per socket operation, like every client timeout here, not a total deadline), on the chain jobs' node client only. Every other call, `getdescriptoractivity` included, keeps its 120 s timeout, and the shutdown abort client its 1 s.
- **The activity budget** stays 1,000 candidate blocks per subject.
- **The windows** are kept: the gap limit's default 20 (at most 1,000), growth by at most 1,000 indexes at once, up to index 10,000 by itself. The cap is no longer provisional. This amends ADR 0036 §6's last point; the rest of ADR 0036 stands.
- **The architecture text** moves to 0.2.11: §8.2 drops "provisional until the perf check" from the window cap. Architecture §3 already gives the import client's calls 120 s, which is unchanged.

### Consequences

- Good: a first sync finishes on a hard drive, with progress committed every range.
- Good: every call but a range's scan keeps its 120 s per-operation timeout, as before.
- Bad: a stalled `scanblocks start` holds the job worker for 15 minutes or more before the client gives up (the timeout is per socket operation, so a reply that trickles in can take longer, as ADR 0036 already notes for every client). Shutdown isn't held up: the abort is a bounded attempt on its own 1 s client, the worker is a daemon, and if the abort fails the kept marker lets the next start recover the scan (T-212).
- Bad: the sizes were measured on one machine. A slower disk can push a range past 15 minutes; that range's call then times out, a client error like any other (T-212), and the range is retried whole at the next sync (T-212's Pending).

## References

- PLAN §1 ("Perf check (M1)", scan protocol, Bitcoin Core integration); architecture §8.2; ADR 0014, ADR 0035, ADR 0036; THREAT_MODEL T-205, T-210, T-212
- PR #643
