# Releasing coin-accounting

How a release is cut, starting with **v1.0.0-rc.1**.

## What a release candidate is

A *release candidate* (RC) is a build whose scope is final: everything planned for v1 is in, and only fixes follow. Its purpose is the owner's test on real data, which agents never see. When a candidate passes that test with no blocking problems, the same code, with only its version set to 1.0.0, becomes v1.0.0.

## Before tagging

- Every v1 pull request is merged into `main`.
- `main`'s CI is green on the commit to be tagged.
- Open issues are triaged: each is either fixed, or accepted as a v1 exception. The accepted exceptions are listed in [`PLAN.md`](../PLAN.md) under the milestones that have them ("The owner accepted these gaps as exceptions for v1").
- The app's version is set for the candidate. It is `0.0.0` today, in `pyproject.toml` (`version`), `backend/coinacct/domain/version.py` (`APP_VERSION`) and `uv.lock` (the `coinacct` project entry, which `make bootstrap` checks), and every report prints it. A test keeps the first two equal. The version uses Python's spelling: `1.0.0rc1` is the tag `v1.0.0-rc.1`. `pyproject.toml` and `uv.lock` are dependency files, so that change goes to the owner as a pull request to merge (ADR 0031 §3).

## Tagging

Tagging is the owner's. Agents never create or push tags.

On the `main` commit that passed CI. A candidate tagged only for the owner's own test can be an annotated tag:

```
git tag -a v1.0.0-rc.1 -m "v1.0.0-rc.1" <commit>
git push origin v1.0.0-rc.1
```

Any release published for other users is signed and verified before it is pushed (ADR 0018, T-606):

```
git tag -s v1.0.0 -m "v1.0.0" <commit>
git tag -v v1.0.0
git push origin v1.0.0
```

## The owner's test pass

Run it on the owner's own machine, with the data directory on the encrypted volume, on a machine where no development work or AI agents run ([`SETUP.md`](SETUP.md); THREAT_MODEL R-6). It follows [`USER_GUIDE.md`](USER_GUIDE.md): the core checks first, then optional ones.

Record each result as pass or fail. Write down problems as in [Reporting a problem](#reporting-a-problem-without-real-data), never with real figures.

### Core checks

- [ ] **Setup.** A fresh clone of the tag (`git clone --branch <candidate tag> <repository URL>`, the tag being tested, such as `v1.0.0-rc.1`), set up per [`SETUP.md`](SETUP.md): `make toolchain`, `make bootstrap`, `make frontend`, then start the app as SETUP step 5 says for your system (on macOS, or on Linux without `$XDG_RUNTIME_DIR`, the launcher command with `--no-browser` and a private window). The page says "Connected to Bitcoin Core (main)." The install steps compare the clone with `origin/main`: if `main` has changed its dependency or toolchain files since the tag, they refuse, so run this soon after tagging.
- [ ] **History in** ([guide §1](USER_GUIDE.md#1-getting-your-history-in)). Your wallets imported (descriptors or addresses), each with a tracking start under Coin tracing. Exchange accounts added and their records entered under Events (by hand: no CSV import in v1). The first sync finishes: every address "scanned" in Holdings, apart from busy addresses (guide §1). On a hard drive the first sync can take a long time. Balances match your wallet software's confirmed balance at the block Holdings shows ("As of block N"); unconfirmed transactions aren't counted, so wait for them to confirm and sync again.
- [ ] **Tags** ([guide §2](USER_GUIDE.md#2-tags-who-owns-what)). Exchange deposit addresses tagged from the graph; a mixing transaction marked, if you have one. Tags survive a Refresh.
- [ ] **Clusters and linkage** ([guide §3](USER_GUIDE.md#3-clusters-and-linkage-who-can-link-your-coins)). Co-spend suggestions accepted or rejected. The sell planner's groups match what you know of who can link which coins.
- [ ] **Capital gains** ([guide §5](USER_GUIDE.md#5-capital-gains)). For a year whose figures you know, the reports' blocking items worked through, then the year summary's realized gains compared against a trusted source (an earlier return, a broker's statement).
- [ ] **One price refresh** ([guide §6](USER_GUIDE.md#6-prices)) on the route you chose, that ends with "The refresh finished." (every source answered). **Record it on issue #648:** only "pass, every source answered". Not the route, no dates, prices, amounts or addresses.
- [ ] **Quit and relaunch.** Quit from the page, start again the way SETUP step 5 says (`make run DATA_DIR=…`, or on macOS (or Linux without `$XDG_RUNTIME_DIR`) the launcher command with `--no-browser`; the path is needed again, unless `COINACCT_DATA_DIR` is set in that shell): your wallets, events, tags and tracking starts are all still there.

### Optional checks

- [ ] Coin tracing in depth: links for purchases received after a tracking start; transfers between your wallets keep their lots.
- [ ] Each report for that year (Form 8949, income, year summary, lots held, audit trail) compared in detail.
- [ ] Exports: "Save to the data folder" puts the file in `exports/` inside the data directory, on the volume.
- [ ] Offline mode: with Core stopped, the app starts in offline mode, shows what it has, and refreshes prices.
- [ ] macOS, if used: the first start with `--confirm-encrypted-volume` and `--no-browser` from SETUP, the launch file opened in a private window.

## Reporting a problem without real data

Agents never see real data, so a report must make sense without it:

- **The screen and section** (for example "Reports, Year summary").
- **What you did** (the button, the kind of event, the order of steps).
- **What you expected, and what happened**, with the error text retyped with placeholders (below).
- Whether it happens every time.

Replace every value that is yours with a placeholder such as `<amount>` or `<txid>`:

- amounts, in BTC or USD
- addresses, transaction IDs and outpoints (`txid:n`)
- xpubs, descriptors and their fingerprints
- labels, and wallet, account and exchange names
- wallet client names you added (a device or app brand)
- a report's input hash, time zone and Accounts line
- file paths: write `<data>` for the data directory. The app's own refusals print the data directory's and `config.toml`'s paths, and a path can hold your home directory's username.
- the RPC username, host names, and the price proxy's address
- device and volume names or UUIDs (a storage refusal can name them)
- exact dates and times, block heights and block hashes tied to your transactions: give only their order ("the sale is after the withdrawal")

Never paste or attach whole logs, `config.toml`, the database, exports or screenshots. Retype only the lines needed, with placeholders.

The agent then reproduces it on regtest or with synthetic data, and fixes it.

## Fixes and further candidates

- Each fix goes in as a normal pull request, reviewed and merged like any other.
- After a round of fixes, the owner tags the next candidate: `v1.0.0-rc.2`, `v1.0.0-rc.3`, …, and repeats the test pass.
- When a candidate passes with no blocking problems, the owner sets the version to 1.0.0 (the same three files) and tags `v1.0.0` on that code, signed as above if it is published for other users.
