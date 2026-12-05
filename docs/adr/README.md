# Architecture Decision Records

MADR-format records of significant decisions (see [ADR 0001](0001-record-decisions-with-adrs.md) and ENGINEERING §4).
- **Status is in each file's front matter.** Any ADR on `main` has been decided by the human's merge.
- This index lists titles only. CI will regenerate and check it (M0).
- When binding documents conflict, [ADR 0018](0018-repository-governance.md) sets which one wins.

| ADR | Title |
|---|---|
| [0001](0001-record-decisions-with-adrs.md) | Record significant decisions as ADRs |
| [0002](0002-local-web-app.md) | Local web app (FastAPI backend + React SPA on loopback) |
| [0003](0003-supported-platforms.md) | Supported platforms are Linux and macOS |
| [0004](0004-node-access.md) | Node access via loopback JSON-RPC with a whitelisted rpcauth user |
| [0005](0005-chain-data-via-core-indexes.md) | Chain data from Core's own indexes; no app-side chain index |
| [0006](0006-storage-on-veracrypt-volume.md) | The app stores its data only on the VeraCrypt volume |
| [0007](0007-price-data-bulk-download.md) | Fiat prices by bulk, date-independent download |
| [0008](0008-per-account-basis-and-identification.md) | Lot identification in every account |
| [0009](0009-lot-flow-and-fees.md) | Lots, gifts, fees and blocking conditions |
| [0010](0010-doxx-propagation.md) | Doxx propagation rules and confidence levels |
| [0011](0011-form-8949-box-selection.md) | Form 8949 rows and box selection |
| [0012](0012-accepted-in-process-egress-risk.md) | Accept in-process egress risk (no OS-level network sandbox) |
| [0013](0013-supply-chain-policy.md) | Supply-chain policy |
| [0014](0014-architecture-baseline.md) | Adopt the v1 architecture baseline |
| [0015](0015-local-authentication.md) | Local authentication: bootstrap file and bearer session |
| [0016](0016-default-browser.md) | Use the user's default browser; no managed profile in v1 |
| [0017](0017-no-dev-live-separation.md) | No technical separation of development and real-data use |
| [0018](0018-repository-governance.md) | Repository governance, agent rules and document precedence |
| [0019](0019-public-descriptor-import.md) | Import addresses and public descriptors only |
| [0020](0020-review-panel.md) | Automated review panel and tripwire; the human merges |
| [0021](0021-standing-method-automatic.md) | Accounts that use their standing method need no lot picking |
| [0022](0022-install-guard-is-hygiene.md) | The install-command guard is hygiene against accidental installs |
| [0023](0023-review-panel-refinements.md) | Review panel refinements: severity rules, round-limit walkthrough, no data-volume checks, no symlinks |
| [0024](0024-native-code-dev-tools.md) | Prebuilt native-code wheels for four development tools |
| [0025](0025-coverage-startup-hook.md) | Allow coverage.py's own start-up hook, pinned by content |
| [0026](0026-workflow-linters.md) | actionlint and zizmor as pinned toolchain binaries, with zizmor's online audits |
| [0027](0027-osv-scanner-audit.md) | osv-scanner as the pinned vulnerability audit, with a dev-time flow to OSV |
| [0028](0028-web-stack-fastapi-uvicorn.md) | FastAPI and uvicorn as the runtime web stack, with pydantic-core's native wheels |
| [0029](0029-minimum-core-31-1.md) | Minimum Bitcoin Core version 31.1 |
| [0030](0030-cruise-mode.md) | Cruise mode: a lighter review panel, gated automatic merges and milestone loops |
| [0031](0031-autopilot.md) | Autopilot: agents merge everything except human decisions |
| [0032](0032-native-frontend-build-tools.md) | Prebuilt native binaries for the frontend build tools (Rolldown, Lightning CSS, fsevents) |
| [0033](0033-e2e-browser.md) | A pinned headless Chrome for the E2E tests |
| [0034](0034-launcher-reads-the-frontend-build.md) | The launcher reads the built frontend at start-up |
| [0035](0035-m1-chain-access-as-built.md) | The architecture text follows M1's chain access as built |
| [0036](0036-m2-import-and-discovery-as-built.md) | The architecture text follows M2's import and discovery as built |
| [0037](0037-graph-libraries.md) | Cytoscape.js and @dagrejs/dagre draw the transaction graph |
| [0038](0038-schema-changes-within-the-data-model.md) | A migration that implements PLAN §2's data model needs no ADR of its own |
| [0039](0039-coin-metrics-usd-reference-rate.md) | USD prices from Coin Metrics' daily reference rate |
| [0040](0040-late-choices-judged-against-a-full-replay.md) | A late choice is judged against a replay without the late choices |
| [0041](0041-utxo-tracing-in-the-lot-engine.md) | How the lot engine traces lots through self-custody coins |
| [0042](0042-price-source-terms-are-the-users.md) | The price sources' terms are the user's to accept |
| [0043](0043-network-fees-are-not-taxable-events.md) | Network fees are never a taxable event |
| [0044](0044-a-stale-choice-takes-the-standing-method.md) | A stored choice of lots the engine can't apply takes FIFO or the standing order, with a warning |
| [0045](0045-reports-run-in-a-request.md) | The ledger view, the JSON reports and report exports run in a request |
| [0046](0046-chain-order-and-the-two-hour-allowance.md) | Chain order and the two-hour allowance in the lot engine |
| [0047](0047-remembered-suggestion-rejections.md) | A rejected suggestion is remembered per address and owner |
| [0048](0048-scan-coverage-blocks-a-traced-wallet.md) | A coin-traced wallet's reports block until its scripts are scanned through the reference tip |
| [0049](0049-native-code-for-mutmut.md) | Prebuilt native-code wheels for mutmut's dependencies |
| [0050](0050-mark-changes-not-first-entries.md) | Coin tracing marks changes after the fact, not first entries |
| [0051](0051-toolchain-hash-pins-for-v1.md) | Hash-pinned toolchain downloads, without signature checks, for v1 |
| [0052](0052-linked-sats-spent-first.md) | Within one lot, a traced transaction spends the linked sats first |
| [0053](0053-m1-perf-check-scan-sizes.md) | M1 perf check: scan range and timeout sizes, window cap kept |

Template: [0000-template.md](0000-template.md).
