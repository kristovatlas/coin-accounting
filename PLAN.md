# Coin Accounting — v1 Plan (Bitcoin Core)

## Context
Greenfield project. Goal: let a Bitcoin holder build a historical record of coin ownership with little effort, then use it for (a) US cost-basis / capital-gains and income reporting and (b) privacy decisions ("which coins are already linked to which identity-knowing party").
Hard constraints:
- Chain data comes **only** from the user's own Bitcoin Core node, over **loopback** JSON-RPC. No block explorers or Electrum servers. A remote node is reachable only through a user-managed SSH tunnel that terminates on loopback.
- The only outbound network use is a bulk, date-independent download of fiat price history, optionally over Tor/SOCKS5.
- Data at rest is protected by keeping the user DB on a VeraCrypt volume. The app adds no crypto layer of its own.
- **Platforms: Linux and macOS.** Avoid OS-specific mechanisms unless both platforms are covered.
- All tax figures are computed in **USD**. Other fiat currencies are for display only.
- Other chains come later; the lot engine is kept chain-agnostic where it's cheap to do so.

Decisions made with the user:
- a local web app
- chain data from Core's own indexes (`txindex`, `blockfilterindex` via `scanblocks`/`getdescriptoractivity`, `txospenderindex` via `gettxspendingprevout`); **no app-side chain index**
- bulk price download
- per-account basis with Specific ID recorded in time
- doxx propagation for any identity-knowing entity
- descriptor import in v1
- in-process egress accepted as a risk (no OS sandbox)
- all three report types, plus an income report

## Architecture
```
Browser UI (Vite + TypeScript + React + Cytoscape.js; all assets bundled, no CDN)
        │  HTTP on 127.0.0.1 only (Host check, one-time token via a bootstrap file → bearer session, no cookies)
FastAPI backend (Python 3.13, uv-managed)
   ├── rpc.py ── Bitcoin Core JSON-RPC (dedicated rpcauth user, server-side rpcwhitelist, loopback only)
   │              node provides txindex + blockfilterindex + txospenderindex (Core ≥ 31.1)
   └── user DB (SQLite, sensitive, on VeraCrypt volume; file mode 0600), including the chain-data cache
       (nothing the app writes lives on plain disk)
```

### 1. Chain data from Bitcoin Core (`backend/coinacct/chain/`)
The app keeps **no chain index of its own**. Bitcoin Core's built-in indexes answer every chain question on demand, and the app caches the answers it needs in the user DB. Maintaining the node (initial sync, pruning, restores, resyncs) is the user's responsibility; the app only checks its settings. Details were verified against BIP158 and Core's source (`rpc/blockchain.cpp`, `rpc/mempool.cpp`, `index/*`) on 2026-09-27, and reviewed by Opus 5.5 and Codex.

- **Node requirements, checked at startup.** If any check fails, including a canary call that succeeds, the app disables all chain RPC and starts in **offline mode** with a clear message (architecture §3):
  - **Bitcoin Core ≥ 31.1.** 31.0 was the first release with `-txospenderindex`; the minimum is the tested, pinned version (user decision, 2026-10-02; ADR 0029).
  - `txindex=1`, `blockfilterindex=1` and `txospenderindex=1`. Each must be reported by `getindexinfo` with `synced: true` **and** `best_block_height == getblockcount()` (retried briefly, since indexes follow the tip asynchronously).
  - An **unpruned** node (`getblockchaininfo.pruned == false`).
  - A matching chain.
  - Disk cost on the node: `txindex` (tens of GB), the filter index (~4–5 GiB in 2019, larger now) and the spender index. M1 measures them.
- **RPC access:**
  - A dedicated `rpcauth` user, restricted in Core by `rpcwhitelist=<user>:<methods>` to read-only methods. The app keeps its own allowlist too, as a second layer. The docs recommend a **generic username** (e.g. `ro-client`): see the canary note below.
  - Loopback only.
  - **Canary:** at startup the app calls a harmless method that is *not* whitelisted (`uptime`). If the call succeeds, the server-side whitelist is missing, and the app disables all chain RPC and starts in offline mode (ADR 0004). Core logs every refused call to `debug.log` as a warning naming the RPC user, so this leaves a usage trace on the node (THREAT_MODEL T-209).
  - JSON-RPC request `id`s are plain counters, since `debug=rpc` logs them.
  - The app never uses the node wallet or the REST interface.
  - Parallel calls are capped below `rpcthreads`/`rpcworkqueue` (16/64 by default).
- **How each question is answered:**

  | Question | Core RPC |
  |---|---|
  | Transaction details, and backward expansion (the tx that created an input) | `getrawtransaction <txid> 2 [<blockhash>]`: decoded, with prevout values and scripts. Prevouts are only included for **confirmed** txs; for an unconfirmed tx, each parent is fetched separately. The genesis coinbase can't be fetched. **BIP30:** `txindex` keeps only the later of the two duplicate coinbase txids, so every cached tx is keyed by (txid, block hash) and fetched with the block hash |
  | Forward expansion: which tx spent an output? | **`gettxspendingprevout [{txid, vout}]`**. It checks the mempool, then `txospenderindex`, and returns the spending txid and block hash. It waits for the index to catch up with the chain before answering, and errors loudly if the index is missing. First the output is classified: OP_RETURN / provably unspendable outputs are shown as terminal "unspendable" (they never enter the UTXO set or the filters) |
  | Is this output spent? | Same call; a spender that is in the mempool is marked *unconfirmed* |
  | Address/script history: every tx paying to or spending from a script | `scanblocks` → candidate block hashes → `getdescriptoractivity [blocks] [descriptors] false` → exact `receive` events (txid, vout, amount) and `spend` events (spend_txid, spend_vin, prevout txid/vout, amount). Core matches per block, so filter false positives produce no events. `include_mempool` is **always false** for block batches; the mempool is handled separately (below). See the scan protocol for how gaps and reorgs are handled |
  | Descriptor/xpub discovery | Descriptors are passed as `{desc, range}` objects (a bare ranged string silently means 0–1000). The window size comes from the M1 measurements. `scanblocks` returns only block hashes, not which derived script matched, so hits come from `getdescriptoractivity` and are mapped to derivation indexes through an app-side script→index table built with `deriveaddresses`. The window is extended (a further scan) only when the highest used index is within the gap limit of its edge. With an unknown script type, the candidate single-sig types (`pkh`, `sh(wpkh)`, `wpkh`, `tr`) go in one scan. `combo()` covers single keys but not taproot. **Multisig requires the full descriptor** |
  | Early/unusual scripts | P2PK via `pk()`/`combo()`; any script via `raw(<hex>)`. Filters contain exact script bytes, so each script type needs its own descriptor |
  | Unconfirmed activity | One separate, ephemeral mempool pass (`getdescriptoractivity [] [descriptors] true` and `gettxspendingprevout`). Its results live apart from the block-backed cache, are shown as *unconfirmed*, and are rebuilt on each refresh, so replaced (RBF), evicted and confirmed txs don't linger |
  | Chain tip, headers, confirmations | `getblockchaininfo`, `getbestblockhash`, `getblockheader`, `getblockhash` |

- **Why this is complete:**
  - A BIP158 basic filter contains, for every tx in the block, the script of each output (except OP_RETURN and empty scripts) **and the script of each output being spent** (except the coinbase). So a scan for a script finds every block where it was paid **or** spent.
  - The false-positive rate is about 1 in 785,000 per script scanned, so it grows with the number of scripts. A 1000-index window of four script types flags about 1% of blocks. Core's exact matching in `getdescriptoractivity` removes the false positives, at the cost of reading each flagged block. M1 measures this.
  - Forward expansion doesn't depend on filters at all (`txospenderindex`).
- **Scan protocol: guarding against silent gaps.** Core's `scanblocks` has a flaw: if the filter index can't return a range, that chunk (up to 10,001 blocks) is **skipped without an error**. `completed` stays true, and `to_height` equals the requested stop height by construction, so neither signals the skip. The same can happen if the index lags the tip, or if a reorg lands mid-scan. The protocol for every scan:
  1. Read the filter index's `best_block_height` (H) and the tip. The scan's stop height S is at most H **and** at most the tip minus 100. Record `getblockhash(S)`.
  2. Scan **bounded height ranges** of 10,000 blocks (sized by M1's perf check, below), rather than the whole chain. Core returns results only at the end of a scan, so each range is processed and committed separately. This makes progress visible and limits how much a failed scan wastes.
  3. After each range: the index height must still be ≥ S, and `getblockhash(S)` must be unchanged. Otherwise the range's results are discarded and the range is retried.
  4. **The newest ~100 blocks never go through `scanblocks`.** Their hashes are passed straight to `getdescriptoractivity`, which reads block and undo data and **errors** rather than skipping.
  5. If `getdescriptoractivity` fails with "Block is not in main chain" (a reorg between steps), the affected range is rescanned, not treated as a fatal error. Any other failure is a hard error.
  6. The remaining risk is a read error or corruption in the node's filter index, which is silently skipped. This is covered by "the node and its indexes are trusted" (THREAT_MODEL §8). We report the behaviour upstream, and adopt a fixed Core version when one exists.
- **Busy scripts:** a tagged third-party script, such as an exchange hot wallet, can have 100k+ relevant blocks. `getdescriptoractivity` has no paging, cap, progress or abort, and builds its whole result in memory. So:
  - calls are capped at a few hundred blocks each
  - each script has an activity budget: `scanblocks` gives the candidate count first, and above the threshold the app warns and asks before continuing
  - the clustering suggestions never auto-expand busy scripts
- **Scan jobs:** Core runs one `scanblocks` at a time **for all RPC users**, and a scan keeps running even if the client disconnects. So:
  - scans are queued and run in the background, with progress from `scanblocks status` over a second connection and cancellation via `scanblocks abort`
  - "Scan already in progress" means *queue busy* and is retried with backoff
  - at startup, and after any client error, the app checks `status` and aborts a scan it left running
  - client timeouts are long but finite: 15 minutes for a range's `scanblocks start`, 120 s for every other call, 1 s for the shutdown abort (M1's perf check)
- **Caching and chain state:**
  - Cached chain data (decoded txs, receive/spend events, spenders) lives in the user DB on the volume, since it reveals which scripts the user cares about. Each row records the block hash and height it came from.
  - Each script or descriptor records its **coverage**: the height range scanned and the hash of the stop block.
  - Negative answers ("unspent", "no activity") are stored as **snapshots**, with the tip hash they were computed against, never as facts.
- **Reorgs and new blocks:**
  - The app keeps a persisted "last seen tip".
  - On startup and on every tip change it finds the fork point by walking `getblockheader` back while `confirmations == -1`.
  - It invalidates every cached row, coverage range and snapshot above the fork height, **at any depth**.
  - It then extends coverage through the new tip using the scan protocol.
  - Derived events that change are surfaced for review.
- **Perf check (M1):** run by the human, per the agent rules in P0.2, on a mainnet node using public scripts that are not the user's. It measures:
  - the sizes of the node's indexes
  - `scanblocks` time per range, for one script and for a ranged descriptor
  - false-positive block counts for different window sizes
  - `getdescriptoractivity` time per block
  - the behaviour of a high-volume public script

  The range size, window size and activity budget are set from these results. Any change of approach needs an ADR.

  **Done: run by the owner on 2026-12-04** (Bitcoin Core 31.1, tip 978,810, its data directory on a USB hard drive, every index synced, nothing else running):
  - **Index sizes:** basic block filter index 13 GB, `txindex` 71 GB, `txospenderindex` 93 GB.
  - **`scanblocks` per range, ranged descriptor** (BIP 32's first test key, `wpkh(…/0/*)`, 10,000 indexes): 100,000 blocks (878,711–978,710) 1,046.07 s (the first, cold), 1,209 candidate blocks; 50,000 blocks 412.13 s, 619; 10,000 blocks 67.87 s, 123.
  - **`scanblocks` per range, one script** (a public address paid in block 960,000): 100,000 blocks 1,033.10 s, 702 candidates; 50,000 376.14 s, 291; 10,000 67.26 s, 24.
  - **Windows** over blocks 878,711–978,710 (indexes; scan time; candidates; with activity; false positives; `getdescriptoractivity` per block): 100: 818.73 s, 21, 1, 20, 0.1022 s; 1,000: 837.02 s, 134, 1, 133, 0.0662 s; 10,000: 868.23 s, 1,209, 1, 1,208, 0.0674 s.
  - **High-volume script** (the genesis address, `1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa`), blocks 878,711–978,710: `scanblocks` 863.98 s, 10,223 candidates; `getdescriptoractivity` on the first 1,000 (the activity budget) 68.68 s, all 1,000 with activity.
  - **Reading:** a scan takes about 7–10 ms per block whatever the number of scripts: it is disk-bound, about one seek per block on a hard drive. False positives are cheap, and the 1,000-block activity budget fits. An earlier run, while Core was still syncing and building its indexes on the same disk, didn't finish its first 100,000-block scan within the check's one-hour limit.
  - **Chosen sizes:** scan ranges of **10,000 blocks** (`chain/scans.RANGE_BLOCKS`, about 70 s each on a hard drive). A 50,000-block range took 376–412 s there, past the RPC client's 120 s timeout, so a first sync could never finish on a hard drive; a range's `scanblocks start` now waits up to **15 minutes** (`chain/scans.SCAN_SECONDS`, the chain jobs' client only), while every other call, `getdescriptoractivity` included, keeps 120 s. The **activity budget** stays 1,000 candidate blocks per subject. The **windows** are unchanged: the gap limit's default 20 (at most 1,000), growth by at most 1,000 indexes at once, up to index 10,000 by itself (a 10,000-index window cost about the same scan time as a 100-index one). ADR 0053 records these sizes.

  The tool: `e2e/harness/mainnet_check.py` (run as `PYTHONPATH=backend:e2e .toolchain/bin/python3 -m harness.mainnet_check --config <data>/config.toml --pick-height <block>`). Run it with the app stopped (Core runs one `scanblocks` at a time for every user). It connects as the app's read-only RPC user, over loopback, with the app's client, and uses only public scripts: BIP 32's first test key (on mainnet no other descriptor is accepted), the genesis address as the high-volume script, and the smoke test's addresses, taken from a block the human has no transaction in. It refuses to measure past the block filter index, aborts the node's running scan only when its own may still be running (T-212; Core's abort isn't tied to a caller, hence the app stopped), requires `--pick-height` on mainnet, prints a Markdown report to paste here, and writes nothing.

### 2. User data model (`backend/coinacct/storage/`, SQLite + versioned migrations; the migration tool is chosen in M0 under the dependency rules)
Amounts are integer sats. Fiat is `Decimal`, stored as a string with a currency code. The tax ledger is USD.
- `entity`: id, name, kind (`self | exchange | employer | merchant | person | unknown`), **`knows_identity`** flag (default true for exchanges and employers), notes.
- `tax_account`: the unit for per-wallet/account basis (Rev. Proc. 2024-28).
  - kind: `self_custody | custodial`; name
  - **standing identification method** (`fifo | specific | …`): what the user or broker has on file
  - For a custodial account: the entity (exchange) and 1099-DA flags.
- `wallet_client`: software/hardware clients (`hardware | mobile | desktop | web | paper | other`). **Labels only**, many-to-many with addresses. An address can live in several clients, e.g. generated on a hardware wallet and imported into a mobile wallet.
- `address`: keyed by **scripthash**, so P2PK and bare multisig work. Fields:
  - optional address string
  - owner entity_id
  - `tax_account_id` (exactly one for owned addresses)
  - label, source, confirmed flag
- `address_client`: many-to-many address↔wallet_client.
- `descriptor`: **public-only** descriptor/xpub, gap limit, highest used index, script→index table, tax_account, client(s).
- Chain-data cache (recomputable from the node):
  - `tx_cache`: decoded txs, keyed by (txid, block hash) for BIP30
  - `activity`: receive/spend events per script
  - `spender`: outpoint → spending tx + block hash
  - `coverage`: per script/descriptor: scanned height range + stop block hash
  - `snapshot`: negative answers, with the tip hash they were computed against
  - `chain_state`: last seen tip
  - Every block-backed row records its source block hash and height.
  - Mempool results are kept separately and are ephemeral.
  - `tx.mixing` flag, set by the user; a likely mix is auto-detected and suggested, never applied (ADR 0010).
- `event`: a typed ledger entry. Types:
  - acquisitions: `buy | p2p_buy | income | gift_in | inherit | opening_allocation_2025`
  - movements: `self_transfer | deposit | withdrawal`
  - disposals: `sell | spend | gift_out`
  - `fee`: a BTC fee an exchange records on its own line, part of the buy, deposit, sale, spend, gift or withdrawal it belongs to (not a second event). It stores its parent event, set only from the exchange export's own identifier or by the user's explicit, change-logged choice, never by a timestamp or amount guess; one tied to none blocks reports (ADR 0043)

  Each event carries: UTC timestamp, sats, USD amount, valuation source, the fee it bears (one event bears a transaction's whole fee; a consolidation's fee goes to its change, ADR 0041, ADR 0043), and links to txid/outpoint or tax_account.
- `lot`: acquisition timestamp, sats, USD basis, origin event.
  - Gifts additionally store donor basis, donor date, FMV at gift, and gift date (dual basis).
  - Inheritance stores FMV at death.
- `lot_fragment`: (holder = outpoint *or* tax_account, lot_id, sats). The engine can recompute it as of any date.
- `lot_link` (ADR 0041): an arrival event (an acquisition, or a withdrawal's moved lots) → a wallet output of the same account it arrived in, with sats, an app-set time and its source (proposed from a record, or the user's). Each self-custody `tax_account` also has a tracking start date and a whole-wallet FIFO setting with an effective-from time; cached txs store their position in the block.
- `identification`: disposal/withdrawal → lot choices, `identified_at` timestamp, method (`specific | standing_order | fifo_default`), and a `late` flag (warning only).
- `disposal_allocation`: disposal → lot_id, sats, basis, proceeds share (net of disposal costs), holding period, and the 8949 box plus the reason it was chosen.
- `block_time_override` (ADR 0046 §6, m0020): a confirmed cached transaction's txid → the time the user gives it in place of its block's, within two hours of it, with the block it was set against, `made_at` and `withdrawn_at`; one holding per transaction.
- `doxx_tag`: outpoint or scripthash, entity_id, **confidence** (`certain | inferred`), reason (`paid_to | change_of | co_spent_with | address_reuse | cluster_backward | received_from | manual`), source txid, `manual_override`.
- `suggestion_rejection` (ADR 0047): a rejected suggestion, per kind (`cospend` for now), address script and rejected entity, with the transaction it was rejected from, `rejected_at` and `withdrawn_at`. At most one holds per kind, script and entity; a withdrawal sets `withdrawn_at`, and nothing is deleted.
- `price`: UTC date, currency, price, source, method, content hash.
- `change_log`: append-only record of every edit to events, tags, identifications, overrides, lot links, wallet tracking start dates, the whole-wallet FIFO setting, and suggestion rejections and their withdrawals (ADR 0047).
- `settings`: time zone, proxy, confirmation threshold, etc.

### 3. Import, discovery, clustering (`services/discovery.py`, `services/tagging.py`)
- **Import:**
  - paste or CSV a list of addresses
  - **descriptors/xpubs (v1), public material only.** A descriptor or key containing private material (xprv, WIF) is **rejected** at import and never sent to the node or stored; the user is shown how to export the public form. Descriptors are derived with Core's `deriveaddresses` (no node wallet) under a gap limit that extends as used addresses are found
  - Each import is assigned to an entity (default "me"), a tax account, and wallet client(s).
- **Discovery:** scan each imported script or descriptor with `scanblocks` (batched into as few scans as possible) to get all funding and spending txs. Those are cached, and owned UTXOs (current and historical) are derived.
- **Third-party tags** work the same way (e.g. an employer's address). Suggestion engine:
  - **Common-input heuristic:** addresses co-spent with a tagged address are suggested as the same entity. This is suppressed for txs the user flags `mixing` (CoinJoin/PayJoin-like). A tx nobody flagged with three or more outputs of one non-zero value gets no co-spend suggestion; one that also spends someone else's coin is offered to the user as a likely mix to flag.
  - A tx that pays the user from a tagged cluster produces a suggested event (e.g. `income` from Employer) (deferred past v1 by the owner, 2026-11-30: see Later; v1 lists receipt suggestions read-only in the sell planner).
  - Suggestions are never auto-applied. The user accepts or rejects each one, rejections are remembered, and the tag records its provenance.

### 4. Graph UI (`frontend/`)
- Cytoscape.js with a DAG layout. Nodes are txs and outputs. Outputs are colored by owning entity, and badges show doxx sets, with certain and inferred links drawn differently (badges deferred past v1 by the owner, 2026-11-30: see Later).
- Click an output to expand backward (funding tx) or forward (spender, via one `gettxspendingprevout` call). Expansion is lazy and uses paging for large txs.
- A side panel shows address/tx details. From it the user can:
  - tag the owner entity, tax account and clients
  - set the mixing flag
  - create or confirm an event
  - set the valuation
  - see the lot fragments in the UTXO
- Other views:
  - address list, entity/account/client manager
  - suggestions inbox (deferred past v1, see Later)
  - exchange accounts and sells
  - lots/holdings as of a date
  - reports
- Wording: the doxx UI says "known links", never "private" or "clean", and keeps a persistent note about heuristics the app doesn't model.

### 5. Doxx propagation (`doxx/`, a pure engine called by `services/`)
The doxx set of a coin is the set of **identity-knowing entities** (`knows_identity`) that can link that coin to the user. Rules are deterministic from the tagged graph, manual overrides persist, and the rules are recorded in an ADR.
1. **Paid to K:** a tx pays an output owned by K (a deposit, a purchase, a payment to an employer or KYC'd person). K sees every **owned input** and every **owned output (change)** of that tx, so all of them are doxxed to K (*certain*).
2. **Received from K:** a withdrawal, salary or other payment the user recorded as coming from K. The received outpoint and its address are doxxed to K (*certain*). This comes from the confirmed event, not from recognizing K's addresses; clustering is only supporting evidence.
3. **Address reuse:** every output ever paid to an address that holds a K-doxxed coin is doxxed to K (*certain*).
4. **Forward:** owned outputs of a tx inherit the union of its owned inputs' doxx sets (*certain*). Exception: for txs flagged `mixing`, outputs inherit only as *inferred*, and inputs are not linked to each other.
5. **Backward cluster:** owned addresses in the same common-input cluster as a doxxed address, i.e. co-spent with it in earlier non-mixing txs, are doxxed to K (*inferred*).
- Doxx sets are multi-valued ({X, Y}). Outputs to third parties are not propagated further.
- **Sell planner:** lists UTXOs by doxx set, with basis, holding period and certainty.

### 6. Prices (`prices/`)
- **USD:** each UTC day's price is **Coin Metrics' daily reference rate** (`PriceUSD`, ADR 0039): a volume-weighted price across vetted exchanges, published for every day since July 2010 and downloaded in bulk from its free community API.
  - Bitstamp's paginated daily OHLCV is the second source. Its typical price, (H+L+C)/3, is compared with the reference rate every day (a review flag), and fills any day the rate lacks. The `method` column records which was used.
  - The bitcoincharts trade archive is no longer used: it was unreachable in October 2026 (ADR 0039).
  - The refresh flags a reference rate that has stopped updating, and M5 checks that every source is still reachable (the owner's live check during the v1 release-candidate test, #648; see M5 below).
  - Coin Metrics' data is CC BY-NC 4.0: non-commercial use only, and the app credits Coin Metrics wherever it shows or exports these prices.
- **Other fiat (display only):** Bitstamp EUR/GBP pairs, or USD × ECB historical FX. **All supported pairs are fetched every time**, so the download doesn't reveal the user's currency or residency.
- **Requests:** made only when the user clicks refresh. They don't depend on user records (events, addresses, tags); only the start of the incremental range depends on what is already cached. An httpx client with an optional SOCKS5/Tor proxy (remote DNS) sends a common browser User-Agent and nothing else.
- **Overrides:** the user can override the valuation per event, e.g. an exchange fill price, the W-2/payroll value for salary, or a timestamped rate for income on a volatile day.

### 7. Lot / tax engine (`tax/`)
A pure, deterministic function of events, recomputed on every change. It can compute state as of any date. Tax rules are **versioned by tax year**, with references to IRS forms, instructions and guidance.
- **Acquisitions create lots:**

  | Event | Basis | Holding period starts |
  |---|---|---|
  | `buy` (exchange) | cost + acquisition fees | date of purchase |
  | `p2p_buy` | fiat actually paid + fees | date of purchase |
  | `income` / mining | USD FMV at receipt time, also recorded as ordinary income | receipt date |
  | `gift_in` | dual basis: donor basis for gains; FMV at the gift, if lower, for losses; no gain/loss between the two. If the donor's basis is unknown, it's *unknown basis* (blocks reports) until the user enters one; zero is offered as the conservative choice and the choice is recorded | donor's date (tacked) for gain basis; the gift date when loss basis applies |
  | `inherit` | FMV at death, or the basis the estate reported (e.g. §2032 alternate valuation date) | always long-term |
  | `opening_allocation_2025` | **optional**, only for *unattached* pre-2025 basis (Rev. Proc. 2024-28). The user enters the allocation and attests to the method and to when it was made. It must be made by the user's first 2025 sale, disposition or transfer, or the 2025 return's due date if earlier (Rev. Proc. 2024-28 §5.02; ADR 0041); the app warns if the recorded date is later. For an account that isn't coin-traced, a shortfall is a placeholder of unknown basis and a surplus blocks; the app warns where the allocated basis, by acquisition date, isn't the unused basis it replaces (the allocation moves basis, it adds none: Rev. Proc. 2024-28 §5.02(2), (5)). Users who already tracked coins per wallet (as UTXO tracing does) don't need it | carried from the allocated lots; on 2025-01-01 it replaces the account's undrawn pool and the fragments on held coins that trace back to pool draws or placeholders; fragments that trace back to links are kept (ADR 0041 §5) |

- **Movements never create lots.**
  - Self-transfers between owned UTXOs move fragments and keep their holding periods. **Where the chain shows which coins moved, the fragments follow the UTXO.** When a transaction spends a UTXO that holds several lots (after coins were merged), fragments leave **oldest first (FIFO)**, unless the wallet has a different recorded method (user decision, 2026-09-28).
  - A `deposit` moves fragments into the custodial tax account.
  - A `withdrawal` moves fragments from the custodial account to the received UTXO. The fragments are chosen by the identification rules below.
  - A lot is created on withdrawal only when the account has no known fragments (buys were never entered). The user must then supply the original date and basis; otherwise it is *unknown basis*.
- **Disposals** (`sell`, `spend`) and **gifts out** (`gift_out`) draw only from lots in the **same tax account** (per-account basis; this also applies to self-custody wallets, Treas. Reg. §1.1012-1(j)(1)–(2)). A `gift_out` is **not** a sale. It removes lots with no gain or loss, and keeps the donor's basis and date for the recipient.
- **Identification timing:**
  - Specific ID counts only if recorded **no later than the sale**. For exchanges, it goes to the broker; through 12/31/2026, the taxpayer's own books and records are also accepted (Notice 2025-7, extended by Notice 2026-20).
  - `identified_at` is stored for every lot choice: exchange sales **and exchange withdrawals**. **Warn only** (user decision, 2026-09-27): a choice made after the sale or withdrawal is flagged `late`. The app shows a warning that the IRS may apply the account's standing order, or FIFO if there is none, together with the result under that method, computed on a replay of the history with every late choice disregarded (an on-time choice the replay can't follow uses the standing method there too). Where the replay would part from the real run it stops, and reports show it (ADR 0040). It notes the flag in the audit trail and on reports, but it **uses the user's choice** and does not block reports.
  - **Stale choices** (ADR 0044, the owner's decision of 2026-11-28): a stored choice the engine can't apply is the one exception to using the user's choice. It names a lot the run hasn't made by that event, or made in another account, or more sats than that lot holds, or lots in an account without lots (one whose buys were never entered). It can be stale after an edit elsewhere, or from the moment it is saved, until #313 checks a choice against what its account holds. The run drops it, takes FIFO (or the account's FIFO standing order) for that event, and lists it as stale. It is then never also `late`. A shortfall FIFO can't cover blocks as missing lots; a withdrawal's, in an account without lots, leaves an unrecorded lot of unknown basis, which blocks. Every report and export shows each stale event's warning and the method used (#323).
  - **Automatic mode** (ADR 0021): an account can use its standing method (FIFO by default) automatically. The lot picker is then skipped, the lots used are shown, and its selections are never `late` (changing a wallet's whole-wallet FIFO setting after the fact is, ADR 0041). In manual mode, the late warning appears only when the chosen lots **differ** from what the standing method (or FIFO) would give.
  - For 2027+ sales the UI warns that the identification must be communicated to the broker.
  - For self-custody wallets, the spent UTXO is the identification; the chain is the timestamped record. This is the app's stated tax position. Within a UTXO that holds several lots, fragments are used by the wallet's recorded method, which defaults to FIFO. A user can switch a wallet to strict FIFO across the whole wallet. How (ADR 0041): purchases and withdrawals into a wallet are linked to the output they arrived in; when a wallet transaction spends coins, what leaves the wallet takes their lots oldest first, then the fee, then the change, whatever the output order; coins received before a wallet's tracking start date with no link draw from a pool of unlinked lots, from the lots in the pool when the coin runs (ADR 0046, built: the two-hour allowance covers links only, and an allowed link runs just before its coin or blocks), and a coin still short gets a placeholder lot of unknown basis (blocking); these aren't supported yet and block the report: more than one leaving event, unclassified outgoing outputs, shared (PayJoin/CoinJoin) and multi-account transactions, identical outputs whose lots would differ, other wallet methods, switching a wallet holding coins back from whole-wallet FIFO, transfers between FIFO and traced wallets, wallets with no tracking start date, and unrecorded receipts after it.
- **Fees** (ADR 0043):
  - acquisition fees add to basis; a buy's fee withheld from the bitcoin bought (a BTC fee line tied to the buy, smaller than the sats bought, counts as withheld; one as large blocks) leaves the lot with the sats credited and the full cash paid as its basis
  - **"oldest" ties** are broken by event id (ADR 0041), everywhere below
  - a trading fee an exchange charges in dollars on a sale reduces its proceeds, as on 1099-DA
  - **a network fee, or a BTC fee an exchange takes on a buy, deposit, sale, spend, gift or withdrawal, is never a taxable event**, from any account: no gain or loss, no Form 8949 row. This is a stated tax position (ADR 0009, ADR 0043) shown on every report. One event bears the whole fee; it is never split by output, and a fee recorded on its own line is part of its event. Where its cost goes:
    - **a sale or spend** (from a wallet, or sent straight from an exchange; an exchange's trading fee taken in BTC too): the fee's sats are part of the disposal: their basis joins the disposal's row for the same lot, or else its oldest row, which keeps its own date. Proceeds are what was received, never reduced by a fee paid in BTC (ADR 0041, ADR 0043). The change never bears the fee. Exchange sales with a fee taken in BTC won't match a 1099-DA's net proceeds and are flagged for review
    - **a transfer between the user's own accounts, or a deposit:** the fee's basis passes to the coins that arrive (from a wallet: the same lot on the destination, else the destination's oldest fragment, ADR 0041); in a consolidation, to the change
    - **an exchange's BTC deposit fee:** the deposit's sats are the gross sats that arrived; the fee takes sats only from the arriving lots (the account's standing method over those lots), and its basis joins the same arriving lot, else the oldest arriving lot
    - **an exchange's BTC withdrawal fee:** like a transfer fee; its basis passes to the first withdrawn output (ADR 0041's canonical order) holding the same lot, else the first output's oldest fragment, which keeps its own date. Into an unlinked wallet's pool, a whole-wallet FIFO wallet or another account, to the same moved lot there, else the oldest moved lot
    - **a gift given:** the fee's sats leave with no gain or loss; their cost isn't recovered
    - **a gift lot with two bases:** a fee's basis that joins a different lot moves the lower of the two; if the receiving lot has two bases, that amount is added to both
  - **a whole-wallet FIFO wallet:** the leaving event's sats take FIFO first, then the fee; its basis follows the event's rule, and a consolidation's fee basis goes to the same lot if any remains, else the oldest remaining lot (ADR 0043)
  - **which lots an exchange fee takes** on a sale, spend, gift or withdrawal: the event's sats first, by its identification or the standing method, then the fee. A specific identification may cover the gross sats; if it covers only the event's sats, the fee takes the standing method (or FIFO), recorded in the identification. An account with no known lots creates its lot over the gross sats, only when coins move out of it (a withdrawal, or a sale, spend or gift sent straight out). A sale, spend or gift sent straight from an exchange is one event; it picks the fee's lots this way, and its basis follows that event
- **Blocking conditions:** unknown basis or unconfirmed txs (below the confirmation threshold) block report generation, as do the coin-tracing cases ADR 0041 doesn't support yet (its §3) and ADR 0043's unsupported cases (a BTC fee an exchange charges that isn't tied to one of its events, or withheld from `income`, `gift_in` or `p2p_buy`; a buy's fee paid from bitcoin already held, or as large as the sats bought; a custodial transaction with more than one leaving event, not counting a fee line; a transaction that is all fee). Late identifications only produce a warning. Each other condition needs an explicit user resolution, which is recorded in the change log; ADR 0041 §3's and ADR 0043's unsupported cases have none until a later ADR.
- **Dates:** events use UTC timestamps. The tax date is converted to the user's configured time zone. Block timestamps can be off by about ±2h, so the user can override them with exchange-recorded times. ADR 0046 (built): chain events run in chain order (block height, position in block, then the canonical output order), each at an ordering moment no earlier than the previous chain event's; the tax date stays the block time's (or the override's) date, and lateness, the tracking-start test, the two-hour allowance and the opening allocation's deadline use the raw time, never the ordering moment; where an ordering moment would reach an event of an account the chain event touches, or fall on another date, the report blocks, naming both events. The override is built with it, within two hours of the block time.
- **Short/long-term:** held for more than one year counts as long-term.
- **Out of scope for v1** (documented, and the UI warns if they seem to apply): lost/stolen coins, forks/airdrops, state taxes, §1015(d) gift-tax basis adjustments. As of 2026-09, §1091 wash-sale rules apply only to stock and securities, not BTC. This is re-checked each tax year, and a future toggle is noted.

### 8. Reports (`tax/reports.py`)
- **Form 8949 CSV:** one row per disposal-lot allocation. **Only taxable disposals produce rows, in every tax year:** `sell` and `spend`. **`gift_out` and fees never produce a row** (ADR 0011, ADR 0043). The box is chosen **per disposal** from (tax year, disposal channel, 1099-DA received?, basis reported?), and the user can override it with the reason recorded:
  - ≤2024: A/B/C (short-term) and D/E/F (long-term). Digital assets without a 1099-B go in C/F.
  - ≥2025: digital assets go in **G/H/I** (short-term) and **J/K/L** (long-term). C/F may not be used for them.
    - on-chain disposals (a `spend` or `sell` settled on-chain: from a wallet, or sent straight from an exchange with no 1099-DA reporting it, ADR 0043) → I/L
    - exchange sells (trades carried out on the exchange) default to H/K (proceeds reported, basis not), including coins **deposited from outside** the exchange, which brokers treat as noncovered
    - G/J only for **covered** coins, i.e. bought inside that exchange account on or after 2026-01-01, when the broker reports basis
    - broker-reported basis and dates may differ from the user's books (Notice 2026-20). The report flags differences for review
    - so are rows whose proceeds and basis differ from the broker's because of a fee taken in BTC, and any fee a broker reports as a sale (ADR 0043)
- **Ordinary income summary** per year: income events with their USD FMV and source.
- **Year summary + holdings:** realized short/long-term gains per year; lots held as of any date, with basis, holding period and unrealized gain.
- **Audit trail:** for each lot, the chain from acquisition event → every tx hop (txids) → identification → disposal. Exported as CSV and JSON.
- Every report embeds the app version, rule-set version, settings, and a hash of its inputs (with coin tracing: also lot links, wallet tracking start dates and the whole-wallet FIFO setting records, ADR 0041).
- **CSV exports are type-aware:** numeric columns are written as numbers, and only free-text columns are escaped against formula injection.

## Repo layout
The module structure and import rules are defined in [`docs/architecture.md`](docs/architecture.md) §2, which is authoritative. Top level:
```
backend/coinacct/{launcher.py, config.py, domain/, api/, services/, doxx/, tax/, chain/, rpc.py, prices/, storage/}
backend/tests/{unit/<module>/, integration/<module>/}
e2e/ (@playwright/test specs) + e2e/harness/ (regtest + backend launcher)
frontend/{src/{views/, graph/, api/client.ts}, vite.config.ts}
docs/{THREAT_MODEL.md, ENGINEERING.md, architecture.md, DEPENDENCIES.md, adr/}
scripts/, Makefile
AGENTS.md (vendor-neutral agent instructions; points to the docs above as binding rules)
CLAUDE.md (one line: `@AGENTS.md`, so Claude Code loads the same rules; no content of its own)
pyproject.toml, uv.lock, package.json, pnpm-workspace.yaml, pnpm-lock.yaml, README.md
```

## Phase 0 — Gating documents (no application code until the human approves all four)
Order: design (this plan) → **P0.1 threat model** → **P0.2 engineering practices** → **P0.3 architecture diagram** → **P0.4 ADRs**. Each is a draft PR the human reviews. After approval, `AGENTS.md` (the cross-tool standard) points to all four as binding, so every agent session honors them. `CLAUDE.md` only imports `AGENTS.md`, so there is a single source of truth.

### P0.1 `docs/THREAT_MODEL.md` (living document)
- **Scope:** assets, adversaries, trust boundaries drawn from a data-flow diagram, STRIDE per boundary plus privacy and tax-integrity threats, an exhaustive list of network flows, accepted risks.
- **Per-threat status:** `Planned | Implemented | Verified | Documented | Accepted | N/A`.
  - *Verified* requires a test that fails if the mitigation is removed.
  - *Documented* is the ceiling for procedural or documentation-only mitigations.
- The threat model is updated in the same PR as any change that affects a threat.

### P0.2 `docs/ENGINEERING.md` (practices; agreed before any code)
The practices live in [`docs/ENGINEERING.md`](docs/ENGINEERING.md), and that file is authoritative. In summary:
- **Supply chain:**
  - pnpm 12 and uv, both with 7-day cooldowns
  - no build or lifecycle scripts; wheels only
  - no auto-installs or auto-downloads
  - every install through Socket Firewall via `make` targets with no fallback
  - dependencies are **resolved, vetted and approved before anything is installed**
  - a lockfile policy check
  - verified toolchain and test downloads
  - audits on every PR
- **CI:** hardened Actions, no secrets, a reproducible frontend build, Linux + macOS.
- **Testing:**
  - E2E first, against the production build under the real CSP
  - a test-time socket guard
  - coverage floors: 85% backend, 95% for `tax/`/`doxx/`/`chain/` from unit + integration tests, 70% frontend
  - per-PR mutation testing
  - anti-test-slop rules and audits
- **Records:** ADRs are immutable after acceptance, and the architecture diagram is hash-locked to an ADR.
- **AI agents:**
  - no real data
  - they propose dependencies but never approve them
  - only the human merges (procedural), except through cruise mode's gate with autopilot (ADR 0030, ADR 0031)
- **Commit signing is not required.**

### P0.3 `docs/architecture.md` — architecture (human-reviewed, stays binding)
- **Contents:**
  - components and trust boundaries
  - module structure, import rules and capability rules
  - the runtime model (one process, job worker, tip poller, watchdog, offline mode, shutdown)
  - local authentication (bootstrap file → bearer session)
  - runtime network flows
  - data at rest
  - the main data flow
  - chain-access sequences
  - build flows
- A change is allowed only through an ADR. A CI check compares the file's hash with the one recorded in the ADR, and fails if they differ.

### P0.4 Initial ADRs
Seed ADRs 0001–0019 in [`docs/adr/`](docs/adr/README.md) record the decisions already made:
- process and governance: ADR usage, repository governance (precedence, procedural merge, no commit signing)
- architecture:
  - local web app, platforms
  - node access, chain data via Core's indexes
  - storage on the volume, price download
  - the accepted egress risk, supply-chain policy
  - the architecture baseline (with the architecture hash)
  - local authentication, default browser
  - no dev/live separation
  - public-only descriptor import
- tax: lot identification in every account, lots/gifts/fees, Form 8949 rows and boxes
- privacy: doxx rules

The same PR adds `AGENTS.md` (and the one-line `CLAUDE.md`), which makes the Phase 0 documents binding for agents.

## Milestones
Every milestone ends by updating the THREAT_MODEL status, any ADRs, and the diagram if needed, and it passes the coverage floors and E2E flow on Linux and macOS.

1. **M0 skeleton**, split so that nothing third-party runs before the human approves it:
   - **M0.1 scaffolding (no third-party packages):**
     - the `Makefile` and the pinned, hash-verified toolchain (`scripts/toolchain.py`, `scripts/toolchain.lock`)
     - standard-library repository checks (ADRs and the architecture hash, install commands, architecture rules)
     - tool config (`pyproject.toml`, `pnpm-workspace.yaml`)
     - a CI workflow
     - the Claude Code guard hooks
     - the proposed dependency list in `docs/DEPENDENCIES.md`
   - **M0.2 toolchain and dependencies:**
     - install the toolchain, and confirm each tool setting marked "verify at setup"
     - `make propose-*` for each approved dependency; Socket review; human approval; `make bootstrap`
     - the lockfile policy check, `make audit`, zizmor/actionlint, and the signature checks for Node and `bitcoind` (deferred past v1: ADR 0051, #15)
   - **M0.3 app skeleton:**
     - the launcher (hardening, storage checks, bootstrap file) and the FastAPI app (Host check, bearer session, CSP)
     - the RPC client with node checks (pruned, chain, version, indexes, canary)
     - VeraCrypt detection on Linux and macOS
     - the regtest harness
     - the first E2E test

     M0.3 is done (2026-10-07; the first E2E test is PRs #153 and #154). On macOS the storage check doesn't detect VeraCrypt itself: it asks the user to confirm the volume (THREAT_MODEL T-401). The macOS storage-check follow-ups are #111 and #112. What it left open is tracked in the THREAT_MODEL rows' "Pending" notes and the `review-panel` issues.
2. **M1 chain access:** node checks (including index sync and the canary), the tx fetch layer, spender lookups, the scan protocol (bounded ranges, gap guards, tip handling), the scan job queue (status/abort, leftover-scan cleanup), busy-script budgets, the chain-data cache with coverage and snapshots, fork-point reorg handling, the mempool pass, and the mainnet perf check.

   M1 is done (2026-12-04). Its code was complete on 2026-10-08; its last item, the mainnet perf check, was run by the owner on 2026-12-04 and is recorded in §1 ("Perf check (M1)"). It set the range size to 10,000 blocks and a 15-minute timeout for a range's `scanblocks` call, and kept the activity budget (1,000 candidate blocks per subject) and the windows (ADR 0053). The merged PRs: the tx fetch layer (#159), the user DB with its migrations and recorded chain (#161), spender lookups (#162), the chain-data cache with coverage and snapshots (#165), fork-point reorg handling (#168), the scan protocol (#171), the user DB wired into the launcher (#172), the mempool pass (#174), start-up recovery and the tip-change job with the reorg review queue (#177), and the job worker, the tip poller and the shutdown abort (#179). Until descriptors and addresses are imported (M2), the chain jobs have nothing to scan. The chain-sync follow-ups from PR #177's review are #178, which PR #179 works through. Where M1 as built differed from the architecture text (among them §8.2's retry rule: a subject waits for the next sync instead of failing the job), architecture 0.2.6 follows the code, as ADR 0035 records; the owner accepts that ADR before this lands. What M1 left open is tracked in the THREAT_MODEL rows' "Pending" notes and the `review-panel` issues.
3. **M2 user DB + import + discovery:**
   - entities, tax accounts, clients
   - address and **descriptor/xpub** import
   - address/UTXO/tx history views

   M2 is done (2026-10-08). The merged PRs:
   - private-key detection and strict address parsing (#183)
   - entities, tax accounts, clients, addresses and descriptors in the user DB (#185)
   - import, with previews and scan subjects (#187)
   - descriptor window growth (#189)
   - the writer lock and per-request readers (#191)
   - the account and import API (#193)
   - the import view (#195)
   - address, UTXO and event history as of the last finished sync (#197)
   - the holdings and history views (#199)

   As built, it differs from this plan in these ways:
   - **Import format:** an import is pasted text, one address per line, or one full descriptor. CSV upload and a bare xpub tried against the candidate script types are deferred (#188), and so are `pk()`, `raw()` and bare `multi()` descriptors.
   - **History detail:** the history views show activity events, balances and the user's own UTXOs, not decoded transactions. Those come with M3's graph.
   - **Window cap:** windows grow on confirmed use through index 10,000 (10,001 indexes), the cap M1's perf check kept (2026-12-04, ADR 0053).
   - **Architecture:** where M2 differed from the architecture text, architecture 0.2.7 follows the code, as ADR 0036 records. The owner accepts that ADR before this lands.

   What M2 left open is tracked in the THREAT_MODEL rows' "Pending" notes and the `review-panel` issues #184, #186, #188, #190, #192, #194, #196, #198 and #200.
4. **M3 graph UI:** backward/forward expansion, the tagging side panel, the mixing flag.

   M3 is done (2026-10-08). The merged PRs:
   - the graph libraries, `cytoscape` and `@dagrejs/dagre` (#204, ADR 0037)
   - transaction and spender expansion for the graph (#205)
   - tagging from the graph, the mixing flag and the append-only change log (#207)
   - tagging follow-ups: the address text checked against its script, the log guarded against replacement, a log holding an id only an outside edit can write refused at upgrade, and import edits logged (#214, #217, #219, #221)
   - the graph view and its tagging side panel (#223)

   As built, it differs from this plan in these ways:
   - **Paging:** a transaction's inputs and outputs are all added at once; paging large transactions, with a node budget, is #225.
   - **Colours:** outputs are coloured by class (yours, someone else's, untagged, unspendable), not per entity yet (#226).
   - **Expansion E2E:** the E2E test opens a transaction, flags it, checks an unspent output and re-tags it; backward and spent-forward expansion need a spend in the regtest harness (#224).
   - **Mixing flag:** the user sets it; auto-detection comes with the clustering heuristics (M4).

   What M3 left open is tracked in the THREAT_MODEL rows' "Pending" notes and the `review-panel` issues #206, #209, #220, #222, #224–#227, #229 (tag provenance per change: done in #232, before M4) and #230 (frontend unit tests).
5. **M4 clustering suggestions + doxx propagation:** certain and inferred links, plus the sell planner view.
   - Progress: the pure doxx engine (`doxx/engine.py`, PR #297); the sell planner's backend, `GET /api/sell-planner` (`services/doxx.py`): unspent outputs by doxx set with each link's certainty and provenance, receipt suggestions, and what may be missing (uncached transactions, unmatched withdrawals). Each coin's basis and holding period, for a sale today (the date in the time zone tax dates are taken in, which the server picks: `as_of=today`), come from the holdings report's `coins`: each lot's part on each coin a coin-traced wallet holds, with its share of the lot's bases and the lot's holding periods. A coin without lots says so (only coin-traced wallets' coins have them), a blocked or refused report shows no figures, and figures resting on choices the reports warn about say so. The sell planner view (`views/SellPlanner.tsx`): coins by doxx set ("No known link" for an empty one) under a persistent "known links only" note (T-505), each link certain or inferred with its provenance, and notices for whatever the plan may be missing (T-511). Auto-detected mixing, as suggestions (ADR 0010): a confirmed, cached transaction nobody flagged that looks like a mix (three or more outputs of one value, and another's coin spent beside the user's) is listed in the plan and offered in the graph; only the user's flag changes the plan (T-504). The user's overrides (`storage/overrides.py`, m0017): on a coin, "they can't link this" removes a link, which also comes off the coins it would have passed on to, and "someone else can link this" adds a certain `manual` link, which propagates; each is listed with an undo, and the links removals kept off are listed (T-511); `POST /api/tags/doxx-override` and `/withdraw`, each logged.
   - Mutation testing (ENGINEERING §3.4, #499): every survivor of the 2026-12-01 full runs on `tax/` and `doxx/` (5,490 mutants) is now killed by a test or listed as equivalent, with its reason, in `backend/tests/mutation-exclusions.md` (99; the file's last section also records the manual sample's two hand-made equivalents, which `mutmut` doesn't generate). The last run's 10 unlisted survivors were checked again with a targeted `make mutation` run.
   - Co-spend suggestions (`doxx/cospend.py`, PLAN §3's common-input heuristic): an unrecorded address spent alongside a recorded one (the user's or a tagged one) is suggested as perhaps that owner's, never applied, and withheld through a flagged or likely mix or an unconfirmed transaction (T-504); the graph returns them and `POST /api/tags/cospend` accepts one. The graph view's transaction panel lists them, with a shared-spend warning, and accepts one for the owner the user picks. A rejected suggestion is remembered per address and owner (ADR 0047, m0016): `POST /api/tags/cospend/reject`, undone from the panel or from the graph view's list of every rejection, and withdrawn by tagging the address as that owner's by hand.

   M4 is done. The owner let it close before its E2E gaps were filled, on condition they close before v1 is declared done (2026-11-30, #504); they are filled now (see "E2E" below). ENGINEERING §3.4's full `mutmut` run on `tax/` and `doxx/` is clean, which the owner made M4's last condition on PR #492 (2026-11-30): `mutmut` was set up in PR #502, and PR #529's three full runs left no unexplained survivor, every one killed by a test or listed as equivalent, with its reason, in `backend/tests/mutation-exclusions.md`. After #605 and #623 changed `tax/`, a rerun on 2026-12-03 (6,050 mutants, one worker; `doxx/` hadn't changed) left 80 survivors matching listed equivalents by diff and 38 new ones. PR #634 kills 15 with tests and lists the rest with reasons (19 equivalent, 3 timeouts a test catches when run alone, and 1 that only times out), and makes the lot engine refuse an outpoint it knows already (T-208). The merged PRs:
   - the pure doxx engine (#297, ADR 0010)
   - the sell planner's backend, `GET /api/sell-planner` (#399), and its view (#404)
   - co-spend suggestions (#407) and the graph's suggestion panel (#408)
   - remembered suggestion rejections (ADR 0047: #414, #426)
   - auto-detected mixing, as suggestions (#443)
   - the user's overrides in the sell planner (#449)

   As built, it differs from this plan in these ways:
   - **Mixing:** detection only suggests; the user's flag alone changes the plan (ADR 0010). The flag is never set automatically: ADR 0010 says heuristics only suggest, and the owner approved T-504's wording as built (2026-11-30, #504).
   - **Receipts** from income and gifts name no payer yet (T-511).
   - **Graph badges:** the graph doesn't show doxx sets or draw certain and inferred links differently; only the sell planner view does (#493; deferred past v1 by the owner, see Later).
   - **Suggested events:** receipt suggestions are a read-only list in the sell planner; none becomes an event, or can be accepted or rejected, and there is no suggestions inbox (#493). Deferred past v1 by the owner (2026-11-30, #504): see Later.
   - **Stored doxx tags:** doxx sets are computed on every plan, not stored as PLAN §2's `doxx_tag`; only the user's overrides are stored (`doxx_override`, m0017).

   **Test audit** (ENGINEERING §3.5; first pass by AI, recorded on PR #492 for the human's approval): weak tests strengthened or deleted, and a manual mutation sample of `doxx/` (22 mutants: 16 killed, 2 equivalent, listed with their reasons in `backend/tests/mutation-exclusions.md`, 4 survivors now killed by new tests). The owner approved this audit on 2026-11-30 (#504), delegating the decision to the AI's recommendation. ENGINEERING §3.4's full `mutmut` run wasn't replaced by the sample: it ran clean afterwards (PR #529, above).

   **E2E** (the gaps tracked for v1 in #504, #411 and #611): each M4 path now has one. Accepting, rejecting and undoing a co-spend suggestion, and the flag withholding it (`cospend.spec.ts`); its withheld messages for an unconfirmed transaction and after a reorg (`cospend-unconfirmed.spec.ts`, `cospend-reorg.spec.ts`); an inferred common-input link and a likely mix nobody marked (`planner-cluster.spec.ts`); a payment's change link and a receipt suggestion until it is recorded (`planner-links.spec.ts`); the planner's notices (`sell-planner.spec.ts`, `planner-unresolved.spec.ts`); the user's overrides, removing a link and adding one to an employer, each undone (#449, `sell-planner.spec.ts`). Not covered: the catching-up notice, shown only while a sync runs, and two notices the app can't reach (#633).

   What M4 left open is tracked in the THREAT_MODEL rows' "Pending" notes (T-504, T-505, T-511) and the `review-panel` issues #300, #303, #348, #402, #403, #405, #406, #409, #411–#413, #415, #416, #429–#434, #447, #448, #450, #451, #453–#455, #493, #498 and #499 (what's left of it: the per-PR mutation runs in CI).
6. **M5 prices:** USD from Coin Metrics' daily reference rate with Bitstamp as the cross-check (ADR 0039), display FX for all pairs, proxy support.

   M5 is done (2026-12-04) except one item: the live check that every price source is still reachable (§6, ADR 0039), which the owner does during the v1 release-candidate test (#648; agents don't run live checks against external services). USD prices come from Coin Metrics' daily reference rate, with Bitstamp's typical price as the day-by-day cross-check and the fill for days the rate lacks; EUR and GBP come from Bitstamp's own pairs, or USD at the ECB's rate, for display (ADR 0039). Every refresh fetches every source and pair, the same requests for every user (T-301), optionally through a SOCKS5 proxy on loopback, such as Tor (T-302). The downloads are checked (gaps, outliers, the cross-check, a stale reference rate) and stored in one batch with each source's SHA-256, or not at all (T-303, T-304). The user starts a refresh from the Prices view (`frontend/src/views/Prices.tsx`), which first asks how to reach the sources, direct or a local SOCKS5 proxy (`POST /api/settings/price-proxy`, m0022), then runs it as a job (`services/price_jobs.py`, `POST /api/prices/refresh`, `GET /api/jobs/{id}`) and shows the last refresh, its staleness and its review flags' counts (`GET /api/prices/status`), with Coin Metrics' credit (CC BY-NC 4.0, ADR 0039; #272 stays open for any later view or export that shows prices). A refresh runs only on the route the view shows, and a queued one checks it again before any download (T-302). `e2e/tests/prices.spec.ts` covers the first-run choice, a refresh through a loopback proxy that fails and stores nothing, a refresh naming another route refused, and switching to direct. The merged PRs:
   - the downloaders and checks: Bitstamp's daily prices (#245), the ECB's rates for EUR and GBP (#247), cents, rate checks and bounds (#249, #251), the download layer for flow F3 (#253, #255), the refresh over every source (#257), the cross-check and the stale flag (#261, #263, #265)
   - the CSV fallback parser (#258, #260, #264)
   - Coin Metrics' reference rate as the USD source (ADR 0039: #268; #269, re-landed as #277), and the sources' terms left to the user (ADR 0042: #282)
   - the price storage and its batches (#326, #333, #336, #339), the price cache service (#329) and the read routes (#331)
   - the proxy choice, the refresh as a job and the Prices view (#640)

   As built, it differs from this plan in these ways:
   - **Requests:** every refresh downloads each source's whole history. There is no incremental range, so not even its start depends on the cache (T-301).
   - **Prices and events:** no report reads a price, and prices don't fill events' USD values; the user enters them (owner, 2026-12-04: not part of M5). So the per-event overrides above are the user's own entries, and holdings still show no value (M7's exception).
   - **Proxy:** only a proxy on a loopback address is accepted, and the app trusts whatever listens there. A refresh already running keeps the route it started with (T-302).
   - **Scheduling:** online, a refresh runs on the chain jobs' worker (architecture §3), so chain syncs and mempool passes wait behind it; one longer than the mempool limit (150 s) blocks traced wallets' reports until the next pass. The Prices view says so while one is queued or running.
   - **Client:** not httpx (§6 above) but Python's `http.client` with the project's own SOCKS5 client (`prices/fetch.py`), so no new dependency. Besides the browser User-Agent and a generic Accept, `http.client` sends `Host` and `Accept-Encoding: identity`; nothing names the app or a library, but the header set and the TLS handshake differ from a browser's (T-302).
   - **Reachability:** no test reaches the real sources (the network guard forbids it), so M5's check that every source is still reachable (§6 above, ADR 0039) is the one item left open: the owner's release-candidate pass for v1 runs a real price refresh, which reaches every F3 host (`community-api.coinmetrics.io`, `www.bitstamp.net`, `www.ecb.europa.eu`; `prices/fetch.py` `HOSTS`), and records it on #648.

   Left open, by the owner's scope for v1 (2026-12-04: M5 is exactly the pieces above):
   - **Reachability:** the owner's live check of every price source, during the v1 release-candidate test (#648, T-304).
   - **CSV price upload:** the parser, service and storage are built, but there is no route or UI, so the fallback isn't reachable from the app; its body limit needs an ADR (#352, T-304).
   - **E2E:** no E2E test covers a successful refresh (#642).
   - **Cancel:** nothing cancels a running refresh after the user switches to a proxy (#644).
   - **Wording:** some of the Prices view's refresh messages can mislead (#645).

   **Test audit** (ENGINEERING §3.5; first pass by AI, recorded on the milestone-closing PR for the owner's approval): weak tests strengthened (43 strengthened with exact expected values, messages and refusals, one of them, `test_a_fetched_price_names_a_hashed_source_t303`, now reaching the hash rule it names; 3 deleted as duplicates of tests that assert more). It isn't approved yet. `prices/` and the price services aren't in `tax/`, `doxx/` or `chain/`, so no full `mutmut` run applies.

   What M5 left open is tracked in the THREAT_MODEL rows' "Pending" notes (T-302, T-303, T-304, and T-408 for the price store's write and read checks) and the issues #246, #254, #256, #262, #270, #272 (Coin Metrics' credit in any later view or export that shows prices; no threat row), #281, #283, #327, #328, #330, #337, #338, #340, #352, #642, #644, #645 and #648.
7. **M6 lot engine:**
   - events, per-account basis
   - identification timing
   - the 2025 opening allocation. Progress: stored as an event with the method the user states and its lots (m0021, `storage/events.py`), one per account and change-logged with its lots; entered and listed through `POST /api/events` and `GET /api/events`; passed to the engine on 2025-01-01, before every other 2025 event, recorded at the moment the user attests they made it (`services/ledger.py`); its lots (`<id>@<n>`) can be chosen like any lot. The audit trail (JSON and CSV) shows the lots it replaced and made, and its late and differing warnings; more sats than the account held (in a coin-traced wallet, more than it can replace: its sats on linked coins aside), or more basis than the lots it replaced, blocks every report. A coin-traced wallet's allocation follows ADR 0041 §5 (`tax/engine.py`): it replaces the pool and the coins' fragments that trace back to a pool draw or a placeholder, keeps the linked ones, and fills the coins whose fragments it replaced, oldest first. The Events view enters one (the method, and each lot's BTC, basis, date, inheritance and gift dates) and lists its lots with their ids (`frontend/src/views/Events.tsx`, `e2e/tests/opening-allocation.spec.ts`)
   - fees (ADR 0043)
   - gifts and inheritance
   - blocking conditions
   - **self-custody UTXO tracing** (ADR 0008 §2, #243): self-transfers, deposits and spends from a wallet take the lots of the outputs they spend. Before it was built, the engine refused self-transfers, and deposits and spends from a wallet used the account's order. Blocked release until built (the owner, 2026-10-09: self-custody transfers are extremely common). Progress: the engine traces coins (ADR 0041 §1–§4); the user DB stores tracking start dates and lot links, change-logged (m0014, `storage/tracing.py`); the services and API routes that manage tracking starts and links are built (`services/tracing.py`); the ledger passes every self-custody account to the engine as a coin-traced wallet, with its tracking start, its checked links and each spend's transaction from the chain cache, and blocks what the chain doesn't bear out or the cache doesn't hold (`services/ledger.py`). Every chain sync caches the confirmed transactions events and links name, up to a bound per sync (`services/named_txs.py`, #372); a link to a coinbase output takes its coin, since a link reads a coinbase's cached copy as it is once its position is known to be its block's first, and blocks until then (`no_transaction`, the next sync's, as a link whose transaction isn't cached or whole yet does, #527), unless what is known already contradicts it (`bad_link`, or `identical_outputs`, across events too, #534), or when its txid is one of BIP30's duplicates (`bad_link`) (`services/ledger._linked`, #372, T-208). The confirmation threshold is the user's setting, 6 until set, 1 to 100 (m0015, `storage/settings.py`, `GET /api/settings`, `POST /api/settings/confirmations`; T-207). Each cached transaction named this way gets its position in its block, from one `getblock` per block (m0018, `chain/txs.block_txids`, `storage/chain_cache.put_position`; ADR 0046 §5). Traced spends run in chain order, each at its ordering moment, with its block time's tax date and its block time as the recorded time for lateness and the opening deadline; one whose moment would pass an off-chain event of an account it touches, or fall on another date, blocks naming that event (ADR 0046 §1, §2; `tax/engine.py` `ChainPlace`, `services/ledger.py`). Coins received from outside go to the engine (`Received`, ADR 0041 §4): each transaction the sync saw paying a traced wallet's script, and spending none of the user's coins, is cached and positioned like a named one, and its coins run in chain order with the spends, drawing from the wallet's pool before its tracking start (judged by the block time) and blocking after it; a pool short of one leaves a placeholder of unknown basis that blocks, and one below the confirmation threshold, or into a wallet with a method tracing doesn't support (with or without a tracking start), blocks, as does one whose cached copy contradicts the sync's record (no in-app fix for cache damage yet, #467), and a reorged-out transaction a wallet received or spent through, or a link names, blocks every report until reviewed (the review queue marks a wallet's, m0019; #359) (`services/ledger._receipts`). The audit trail, JSON and CSV, names each received coin by its outpoint and lists its draws. Wallet transactions no stored event names go to the engine too (`WalletTx` with no leaving event, ADR 0041 §2): each transaction the sync saw spending a traced wallet's coin is cached and positioned, and one no event records runs in chain order; a consolidation (every output back to the wallet) traces, its coins' lots moving onto the new coin, and one paying anyone else, or another of the user's accounts, blocks (`unclassified_output`) until the user records what it did; one the cache can't vouch for, below the threshold, or from a wallet with a method tracing doesn't support blocks (`services/ledger._unnamed`). The trail names such a transaction by its txid. An allowed linked arrival recorded at or after its coin's block time runs just before its coin's transaction, with its own tax date and the earlier of its two times as its recorded time; one whose tax date is later than its coin's, or whose move would reorder it against another event of its accounts, blocks (ADR 0046 §3, `services/ledger._moves`). A traced wallet with a script the chain sync hasn't scanned through the reference tip blocks (`scan_incomplete`, ADR 0048, #465): during the first sync, after a new address or a wider descriptor window, or while a catch-up is under way, online or offline. Unconfirmed transactions only the mempool holds block too: the chain jobs keep the last mempool pass in memory (`services.jobs.LastMempool`, never stored), refreshed every poll between blocks, and each transaction it saw paying or spending a traced wallet's script blocks that wallet (`unconfirmed`), as does a traced wallet with a script no holding pass covered (`mempool_unchecked`): refused, added since, or every script while none holds (since start-up, after a failure, at another tip than the run's snapshot, or too old). Offline, no pass runs and none blocks (`services/ledger._unconfirmed`). A coin from outside the user's wallets that its links cover only in part is passed to the engine as received, so the part they don't cover draws from the wallet's pool before the tracking start and blocks as an unrecorded receipt after it, as an unlinked coin's sats do (ADR 0041 §4). Reports mark coin tracing records changed after the fact (ADR 0041 §5, as ADR 0050 amends it): a link removed or entered again after its coin was spent, and a later tracking start, judged against the account's last start, set or changed after a coin it classifies arrived; never a record's first entry (`services/ledger.after_the_fact`). Every report lists every mark, whatever its tax year, since a lot change moves a later year's basis; the audit trail's envelope list is §5's mark there; the marks are in the input hash. The Reports view's notice has no E2E test yet (#461). The UI's Coin tracing view sets and clears each wallet's tracking start, lists, adds and removes an event's links, and sets and withdraws ADR 0046 §6's block-time overrides (`frontend/src/views/Tracing.tsx`, `e2e/tests/tracing.spec.ts`); the Reports view's texts point to it. The block-time override is built (m0020, `storage/block_times.py`, `GET`/`POST /api/block-times`; the ledger applies one that holds for its transaction's block and blocks one that doesn't, `override_stale`)

   M6 is done. The lot engine (`tax/engine.py`) is built and tested, with the items above: events and per-account basis, identification timing (ADR 0040, ADR 0044), fees (ADR 0043), gifts and inheritance, the blocking conditions and the 2025 opening allocation. So is the self-custody UTXO tracing that blocked release: the engine traces coins (`tax/tracing.py`, ADR 0041), the ledger passes every self-custody account to it as a coin-traced wallet (`services/ledger.py`), and the user sets tracking starts and links (`services/tracing.py`, the Coin tracing view, `e2e/tests/tracing.spec.ts`). `e2e/tests/whole-flow.spec.ts` links a wallet's purchase to its coin and follows the coin's deposit to a sale on Form 8949. ENGINEERING §3.4's full `mutmut` run on `tax/` is clean: on 2026-12-04, at 1a302cb, it generated 6,061 mutants and checked the 5,251 in `tax/` (5,149 killed, 99 survived, 3 timed out). Every survivor and timeout matches one listed in `backend/tests/mutation-exclusions.md` by its diff (four renumbered by #634's change to `_receive` and `_apply_traced`). `doxx/` hasn't changed since its last clean run (2026-12-01). The run was on the suite before the test audit below, whose deletions each keep their assertions in another test (`test_a_blocked_self_transfer_that_names_lots_blocks_once_with_its_reason`, `test_an_exchange_withdrawal_fee_carries_its_basis_to_the_withdrawn_coins_adr0043` and `test_any_mix_of_transfers_conserves_sats_and_basis`, `test_allocating_fewer_sats_than_held_leaves_a_placeholder_t509`, `test_adr0041_second_example_a_transfer_carries_the_fee_basis_to_the_destination`; T-501).

   The owner accepted these gaps as exceptions for v1 (2026-12-04):
   - **Reorged-out transactions:** one a wallet received or spent through, or a link names, blocks every report, and nothing in the app clears it once its events are checked (#359, T-506).
   - **Account setup:** nothing sets an account's standing lot order, or switches its mode after it is created (#319). So Verification's "record sell with timely identification" step isn't built: the whole-flow sale is FIFO by default.
   - **E2E gaps:** no E2E test shows a late choice's warnings or a stopped replay in the Reports view (#401), or a blocked report's item texts (#461).

   **Test audit** (ENGINEERING §3.5; first pass by AI, recorded on the milestone-closing PR for the owner's approval): weak tests strengthened or deleted (33 strengthened with exact expected values, blocks and messages, 1 renamed; 3 deleted or merged as duplicates of tests that assert more, and 1 duplicate parametrized case dropped). It isn't approved yet.

   What M6 left open is tracked in the THREAT_MODEL rows' "Pending" notes (T-501, T-506, T-508, T-509) and the `review-panel` issues #238, #241, #244, #274, #275, #286–#288, #291, #293, #299, #306, #309, #311–#313, #317, #319, #322, #325, #344–#346, #350, #351, #353, #355, #359, #361, #366, #368, #373–#376, #378, #380, #382, #390, #401, #418, #456–#458, #461, #462, #467–#469, #471–#473, #476, #477, #479, #481, #482, #484, #486, #488, #490, #496, #500, #506, #507, #510, #515, #518, #528, #540, #543, #547, #549, #578, #580–#582, #587, #592, #593, #595, #597, #599, #607, #609, #626–#629, #631, #632 and #635, and in #637 (the per-PR mutation runs in CI).
8. **M7 reports:** 8949 CSV (box selection per tax year), income summary, year summary/holdings, audit trail. Every report shows each stale choice's warning and the method used instead (ADR 0044, #323). Every report prints ADR 0040's position (late choices judged against a full replay) and shows a stopped late-choice replay (`Result.replay_stopped`, the event, and that later warnings used the user's lots: ADR 0040). Progress: the JSON report routes are built (`GET /api/reports/8949`, `/income`, `/summary`, `/holdings`, `/audit-trail`), with the stale and late warnings, the positions and a stopped replay. The audit trail lists each event of the year with the lot movements the engine records for it (allocations and fee carries, gifts, moved parts, created lots), how its lots were chosen and whether late or stale, each stored event's txid, where a consolidation's or a wallet gift's fee basis went (ADR 0043, #293), and what the engine doesn't record yet, such as the basis a sale's, spend's or transfer's fee carry moved. Every report, blocked or not, carries the envelope (T-503, T-507, #358): the app version, the settings that affect tax treatment (the time zone, the confirmation threshold, and each account's kind, standing order, automatic mode and 1099-DA flag), the rule set (`ruleset`, the built report's), an input hash over the ledger run's input from the same snapshot (coin tracing's input and what the ledger's chain checks block among it) and its format (`input_hash_format`), and the unsupported list. The UI's Reports view shows all five for a chosen tax year, each with its stale and late warnings, ADR 0040's position (a blocked report's too), a stopped replay and its envelope, and a blocked report's blocking items instead of figures; it warns when the five reports' input hashes differ. The hash covers coin tracing's change log (tracking starts and links, with edits, removals and times: ADR 0041 §5; the whole-wallet FIFO setting's records join it when that setting is built), but not price rows (no report reads one yet) or the block time overrides' change log. The type-aware CSV writer (`storage/exports.py`, T-702) is built, and so are the exports: `POST /api/exports/<report>` writes a report to `<data>/exports/` and `/download` returns it for the browser, after the Reports view's confirmation that warns where the browser saves it; CSV for every report with the envelope after its rows, and with every late choice's standing-method figures (the audit trail's CSV carries what its JSON shows: each event's and part's figures, the term and basis rule, and the lots' accounts), JSON for the audit trail too; refused once shutdown has begun (ADR 0045). The E2E test `e2e/tests/exports.spec.ts` saves and downloads a year's Form 8949; the whole-flow test that ends with it is built in part (Verification, End-to-end; #494).

   M7 is done. The five reports are built, as JSON routes and in the Reports view: Form 8949 with its box per tax year, the income summary, the year summary, holdings and the audit trail, each with its stale and late warnings, ADR 0040's position, a stopped replay and the envelope (T-503, T-507). So are the exports: CSV for every report, JSON for the audit trail too (`storage/exports.py`, `e2e/tests/exports.spec.ts`). The whole-flow test ends with the year's 8949 export (`e2e/tests/whole-flow.spec.ts`). The 2026-12-04 `mutmut` run on `tax/` (M6, above) covers `tax/reports.py` and `tax/rules/` too.

   The owner accepted these gaps as exceptions for v1 (2026-12-04):
   - **Form 8949 boxes:** the user can't override a disposal's box with a reason, or enter a broker's 1099-DA figures (#360, #301). The box comes from the account, so from 2025 every exchange sale goes in box H or K (ADR 0011's defaults, T-510).
   - **Income:** the income summary's rows name no source.
   - **Holdings:** no value or unrealized gain, which need prices (M5).
   - **E2E:** no E2E test checks the income summary's, the year summary's or holdings' figures (#574).

   **Test audit** (ENGINEERING §3.5): M6's, above, covers M7 too.

   What M7 left open is tracked in the THREAT_MODEL rows' "Pending" notes (T-503, T-507, T-510) and the `review-panel` issues #296, #298, #301, #304, #307, #316, #323 (only a test that every CSV export carries each stale warning remains), #347, #360, #365, #367, #369, #370, #397, #400, #419–#425, #428, #435–#442, #444–#446, #460, #466, #475, #480, #503, #513, #520, #546, #548, #556, #557, #559, #561, #563, #565, #567, #574, #576, #601, #602, #604, #610 and #625.
9. Later:
   - **doxx badges on the graph** (#493): each output of yours marked with who can link it, certain and inferred drawn differently. Deferred past v1 by the owner (2026-11-30); the sell planner shows the same links.
   - **suggested events and the suggestions inbox** (#493): a payment from a tagged cluster offered as an event to accept or reject, with one place to review every suggestion. Deferred past v1 by the owner (2026-11-30, #504); the sell planner lists receipt suggestions read-only, and the user records the event by hand.
   - exchange CSV import
   - in-app lock (see threat model open questions)
   - lost/stolen and airdrop events
   - **an app-managed Bitcoin Core node,** if the app ever starts the node itself. Today the user runs it, and the app starts no child processes (architecture §2 and §3). So this needs an ADR, an architecture update (§2 `subprocess`, §3 child processes, §5 the node's P2P traffic becoming app-started, §6 the datadir no longer user-managed) and a threat-model update (T-201–T-203, T-209). Requirement (owner, 2026-10-06): the user chooses where the node keeps its data, `-datadir`, and optionally `-blocksdir` for the block files. The full chain doesn't fit on many laptop disks, and pruning isn't an option, because the app needs an unpruned node with its indexes. `-blocksdir` moves only the block files: the chainstate and the indexes stay under `-datadir`, so the app checks free space on both locations before starting the node, and checks their file systems (#111). It never silently defaults to the home directory. The ADR also decides whether the app warns when the datadir isn't on an encrypted volume (T-209: `debug.log` and the RPC credentials live there).
   - **hard-fork coins (next after v1):** e.g. BCH from BTC, BSV from BCH.
     - **Timing:** the forked coins are ordinary income at FMV, and that value is also their cost basis (Rev. Rul. 2019-24). Income is recognized when the user gets *dominion and control*. For self-custody coins this is usually the fork block's time. For coins held on an exchange, it is when the exchange credits them. The app records both dates and lets the user choose.
     - **Pricing:** just after a launch, prices often spike on thin volume. So valuation won't use the first print. It uses a volume-weighted average over a window, starting when volume or liquidity first crosses a threshold, optionally across several exchanges. The method and window are recorded with the value, and the user can override them.
     - **Needs:** a forked-chain node or data source, which is a new flow and needs an ADR and a threat-model update. It also needs price history for the forked asset.
     - **Privacy:** claiming forked coins by moving them on the other chain reveals the same keys and UTXOs there, and can link the user's BTC coins to whoever sees the forked-chain transaction (e.g. an exchange). The doxx model must account for this.
   - other chains (account-based FIFO/LIFO) once their privacy model is settled

## Verification
- **Unit tests (pytest):**
  - scan protocol: range sizing, stop height below the index height and the tip−100, stop-hash checks, the tip-window path through `getdescriptoractivity`
  - descriptor handling: `{desc, range}` objects, script→index mapping, gap extension, rejecting private keys
  - output classification (unspendable/OP_RETURN) and BIP30 (txid, block hash) keys
  - cache invalidation on reorg
  - doxx rules on hand-built graphs, covering every rule and the mixing exception
  - the lot engine against hand-worked tax scenarios:
    - pro-rata moves
    - withdrawals moving lots
    - all three gift outcomes
    - late identification (flagged and warned, choice kept; judged against a full replay, its stop reported)
    - the 2025 opening allocation
    - fees (ADR 0043)
    - the 1-year boundary
  - 8949 box selection per tax year
- **Regtest integration:** script `bitcoind -regtest` to:
  - mine blocks
  - derive descriptor addresses
  - make self-transfers
  - pay an "exchange" address and reuse an address
  - make a CoinJoin-like tx
  - spend change
  - force reorgs, including one during a scan and one while the app is stopped (`invalidateblock` in the test harness, never in the app)
  - make the filter index lag the tip
  - add mempool txs that are then replaced (RBF) or evicted

  Then assert that discovery, forward/backward expansion, cache invalidation, doxx tags and lot flow all match expectations.
- **End-to-end** (Playwright, Linux + macOS): run the backend + UI against regtest and drive the whole flow: import descriptor → expand graph → tag exchange → record sell with timely identification → export 8949. The network guard's log confirms that the app made no unexpected connections (the regtest node and the harness run outside it). Built in part: `e2e/tests/whole-flow.spec.ts` imports a descriptor; expands the graph along a wallet's coin, backward to the coinbase it came from and forward to its deposit to an exchange, and tags the deposit's address as the exchange's; records the wallet's purchase and links it to the coin, and records the deposit and, in the automatic-mode exchange account, two purchases and a sale; and exports the 8949. The sale is statutory FIFO with no standing order, so it draws on the deposited lot, the oldest: the 8949 row shows that lot's date and its basis, which keeps the deposit fee's basis (ADR 0043: the lot's sats are net of the fee, its basis isn't), and no late choice. Each wallet gets its tracking start in the Coin tracing view first. The harness makes the coin and the deposit on a chain with fixed block times (`e2e/harness/deposit.py`). The harness runs the launcher under a network guard (`e2e/harness/net_guard.py`), an audit hook that logs every connection, datagram, listener and name lookup off loopback, and every child process, made through Python's audited calls; every spec's teardown fails if the log holds anything or the guard couldn't log a finding, shutdown included. Its limits are listed under THREAT_MODEL T-305: native code calling the C library directly, children started with no audit event, sockets the kernel binds implicitly, start-up code before the hook, other interpreters in the process, and `localhost`, trusted to resolve to loopback. The deposit is recorded through the API, since the Events form has no transaction field yet (#319). Not yet: an identification recorded before the sale, since no route sets an account's standing order (#319); the sale is FIFO by default. The owner accepted this gap for v1 (2026-12-04, M6).
- **Mainnet smoke test:** run **by the human** on their node with a small address set once M1–M3 land. Agents do not take part.
