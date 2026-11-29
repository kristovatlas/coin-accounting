---
status: proposed
date: 2026-11-29
deciders: repository owner (human), drafted by Claude Code
architecture_sha256: 1c1e9cb5f326d171587c7d08d4a0a3126b5ece00ffa8197f3f2be475746ad259
amends: 0014
---

# 0045: The ledger view and the JSON reports run in a request; report exports run on the job worker

_This ADR amends architecture §3, the runtime model adopted by [ADR 0014](0014-architecture-baseline.md), for one kind of work: building a report from the user DB. The architecture text changes to 0.2.9, and its new SHA-256 is recorded above._

## Context and Problem Statement

Architecture §3 says that long work is handed to the job worker and never run in a request. Its threads table lists "report generation" among the job worker's jobs, next to scan ranges, activity batches and price refreshes.

Two kinds of route build tax figures from the user DB:
- **`GET /api/ledger`** (merged in M6) runs the lot engine once over the stored events and choices, and returns the allocations, lots and warnings.
- **The JSON report routes** (`GET /api/reports/8949`, `/income`, `/summary` and `/holdings`, PR #356) run the same pass, then the pure report builders in `tax/reports.py`.

Both run on the request workers. The review panel on PR #356 (round 2) found that the report routes don't follow §3's text. The ledger route already departs from it in the same way.

What the job worker is for, in §3:
- Serializing work that would contend: Core allows one `scanblocks` at a time.
- Giving long work an id, progress and cancel.

An engine pass is different:
- It makes no node call and no write.
- It reads one snapshot of the user DB on a per-request read-only connection (§3, Database).
- For a personal ledger, it finishes in milliseconds to seconds.

Moving it to the job worker would bring costs:
- Every report view would turn into a job id to poll.
- The view would wait behind any running scan.
- The worker would have to run in offline mode, where §3 says reports work from the cache.

Writing a report to a file is different from viewing it:
- It touches the filesystem through the export path (T-702).
- It may be large.
- The user may want to cancel it.

## Decision Outcome

1. **Views run in a request.** The ledger view and the JSON reports run on the request workers, like other DB reads. Each is one engine pass over a read snapshot of the user DB, followed by the pure builders. It makes no node call and no write, and it never waits on the job worker.
2. **Exports run as jobs.** Writing a report to a file runs as a job on the job worker, with an id, progress and cancel. This covers the Form 8949 CSV and the later exports.
3. **"Long work" in §3** now means work that calls the node, writes the DB in bulk, or writes files. An engine pass over the stored data is not long work under this ADR.
4. **The architecture text** changes to 0.2.9:
   - The request workers' row names the ledger view and the JSON reports.
   - The job worker's row says "report exports" instead of "report generation".
   - The new SHA-256 is recorded above (ADR 0014).

### Consequences

- PR #356's routes, and `GET /api/ledger`, follow §3 without being changed.
- **A risk accepted.** A very large ledger can hold a request worker for as long as its engine pass takes, and several report requests at once each take a worker. This holds for a single user on localhost, with the SPA making the requests.
- **If that changes:** if a ledger grows large enough for this to matter, a later ADR can add a size or time limit, or move views to the job worker.
- **If the owner rejects this ADR,** the report routes and the ledger route move to the job worker instead, as §3 says now.

## References

- docs/architecture.md §3 (0.2.8 → 0.2.9)
- ADR 0014 (the hash workflow)
- PR #356, review panel round 2 (GPT-5.6-sol functional and security)
- THREAT_MODEL T-702 (exports)
