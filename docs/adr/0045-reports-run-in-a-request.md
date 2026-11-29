---
status: proposed
date: 2026-11-29
deciders: repository owner (human), drafted by Claude Code
architecture_sha256: 861a20b69e60b55ba6d7f5a8368ef0a2813441ba78a9900854c20010c229956e
---

# 0045: The ledger view, the JSON reports and report exports run in a request

_This ADR changes the text of architecture §3, the runtime model, for building reports from the user DB, and §6's Temp row for an export while it is written. ADR 0014's hash workflow is unchanged. The architecture text moves to 0.2.10, and its new SHA-256 is recorded above. The same change adds the 0.2.9 version row that ADR 0043's text change never got._

## Context and Problem Statement

Architecture §3 says that long work is handed to the job worker and never run in a request. Its threads table lists "report generation" among the job worker's jobs, next to scan ranges, activity batches and price refreshes. §3 doesn't say what "long work" is, but it already runs some node calls in a request: an import's `getdescriptorinfo` and `deriveaddresses`, bounded by ADR 0036.

Two kinds of route build tax figures from the user DB:
- **`GET /api/ledger`** (merged in M6) reads one snapshot of the stored events and choices, and runs the lot engine. The engine runs once, and once more for each stale choice it finds (ADR 0044; #322 tracks that cost).
- **The JSON report routes** (`GET /api/reports/8949`, `/income`, `/summary` and `/holdings`, PR #356) do the same, then run the pure report builders in `tax/reports.py`.

Both run on the request workers. In round 2, the review panel on PR #356 found that the report routes don't follow §3's text. The ledger route already departs from it in the same way.

What the job worker is for, in §3:
- Serializing work that would contend: Core allows one `scanblocks` at a time.
- Giving long work an id, progress and cancel.

It runs only online. The runtime starts neither it nor the tip poller when the node is unreachable (T-203). Yet §3 promises that reports work from the cache in offline mode.

The engine's run is different from that work:
- It makes no node or network call: prices come from the stored cache.
- It makes no write. (Writing an export's file is one `storage/` write after the run.)
- Its length depends on the user's own records, not on the chain.

The Form 8949 CSV and the other exports are the same run and the same builders, rendered as CSV (type-aware, T-702), or as JSON for the audit trail, which PLAN asks for in both forms. Architecture §6 gives an export two destinations:
- a file under `<data>/exports/`;
- a browser download: a POST that returns a blob, which the browser writes (R-5).

## Considered Options

1. **Views and exports run in a request.** The JSON views and the exports run on the request workers. "Long work" is named: work whose length grows with the chain or depends on the network.
2. **Views run in a request, exports run as jobs.** This would need a job worker that runs offline but accepts no chain jobs (T-203), and a way to hand a finished job's output to the browser download, which §6 describes as one POST.
3. **Everything runs on the job worker,** as §3 says now. Every view becomes a job to poll, and waits behind any running scan. Reports stop working offline unless the worker runs offline too (T-203).

## Decision Outcome

Option 1.

1. **What runs in a request.** The ledger view, the JSON reports and report exports all run on the request workers. Each one:
   - reads one snapshot of the user DB, and closes it before the engine runs. The snapshot holds everything the run uses: events, choices, settings, and any cached prices;
   - runs the engine: one pass, rerun once per stale choice (ADR 0044). Holdings runs it once more, over the events up to its date;
   - then runs the pure builders.

   None of them makes a node or network call, or writes the DB. Prices come from the stored cache, and a report never starts a price refresh (F3 stays on the job worker). The exports covered are every report §6 lists: the Form 8949 CSV, income, the summaries and the audit trail.
2. **Where an export goes.** An export's text goes to one of §6's two destinations. It is type-aware CSV (T-702), or JSON for the audit trail, which T-702's escaping doesn't apply to:
   - returned as the browser download's blob, after the confirmation that warns about the destination, over a POST with the bearer header (§6, T-108);
   - written under `<data>/exports/` by `storage/`, under a name the app chooses. `storage/` never writes over an existing file, and never leaves one partly written under the export's name: it writes in `<data>/tmp`, which is cleared at start and at shutdown, and moves the file in when it is complete with a move that refuses an existing name (a hard link, never `rename`, which replaces; #363). An export whose write or move fails leaves nothing under its name. Once shutdown has begun, `storage/` refuses an export's write, so nothing is staged in `<data>/tmp` after it is cleared.

   This works offline as well as online.
3. **Long work** is now named in §3: work whose length grows with the chain or depends on the network. That means scan ranges, activity batches and price refreshes, and it stays on the job worker. ADR 0036's bounded node calls and these report routes are not long work. The job worker's row no longer lists report generation.
4. **The architecture text** moves to 0.2.10:
   - §3's event-loop, request-worker and job-worker rows change as above.
   - The header names ADR 0043 and this ADR.
   - The changelog gets ADR 0043's missing 0.2.9 row and this ADR's 0.2.10 row.

### Consequences

- PR #356's routes, and `GET /api/ledger`, follow §3 without being changed. So will the Form 8949 CSV route.
- **A risk accepted (R-15).**
  - Every report request ties up a request worker for the length of its engine run. That length grows with the number of events and with the number of stale choices (#322).
  - Several requests at once each tie one up, and could hold every request worker, so other synchronous routes would wait.
  - A run isn't cancelled when the client leaves. At shutdown, uvicorn waits for open requests only for its graceful timeout (5 s); a run still going after that is abandoned, and the coordinator's deadline ends the process. A run holds no DB connection while the engine runs, and its export's write is refused once shutdown has begun. An export that reaches its write after the volume is gone is refused by `storage/`'s device checks (T-401).
  - An export to `<data>/exports/` writes one file there through `storage/`, and the write can fail (a full disk or a dismounted volume). Decision 2 is the requirement that a failure leaves nothing under the export's name (T-108, T-407).
  - The framework (FastAPI) encodes a route's JSON reply on the event loop, after the worker returns. A very large ledger or report reply holds the loop, and so every route, while it is encoded. A later change can render the reply in the worker.
  - It takes the bearer session to do this (T-103). There is a single user on localhost, and the SPA makes the requests.
  - A later ADR can add a limit, or move these routes to the job worker, if a real ledger makes this matter.
- **If the owner rejects this ADR,** the report routes and the ledger route move to the job worker as §3 says now (option 3). The job worker would then need to run offline.

## References

- docs/architecture.md §3 and §6 (0.2.8 → 0.2.10)
- ADR 0014 (the hash workflow)
- ADR 0036 (bounded node calls in a request)
- ADR 0043 (the 0.2.9 row)
- ADR 0044 (the rerun per stale choice)
- PR #356, review panel round 2
- THREAT_MODEL:
  - T-103 (the session)
  - T-108 and T-407 (where exports go)
  - T-203 (no job worker offline)
  - T-702 (escaping)
  - R-15
