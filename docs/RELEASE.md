# Releasing coin-accounting

How a release is cut, starting with **v1.0.0-rc.1**.

## What a release candidate is

A *release candidate* (RC) is a build whose scope is final: everything planned for v1 is in, and only fixes follow. Its purpose is the owner's test on real data, which agents never see. When a candidate passes that test with no blocking problems, the same code becomes v1.0.0.

## Before tagging

- Every v1 pull request is merged into `main`.
- `main`'s CI is green on the commit to be tagged.
- Open issues are triaged: each is either fixed, or accepted as a v1 exception. The accepted exceptions are listed in [`PLAN.md`](../PLAN.md) under each milestone ("The owner accepted these gaps as exceptions for v1").
- The app's version is set for the candidate. It is `0.0.0` today, in `pyproject.toml` (`version`) and `backend/coinacct/domain/version.py` (`APP_VERSION`), and every report prints it. A test keeps the two equal. `pyproject.toml` is a dependency file, so that change goes to the owner as a pull request to merge (ADR 0031 §3).

## Tagging

Tagging is the owner's. Agents never create or push tags.

On the `main` commit that passed CI:

```
git tag -a v1.0.0-rc.1 -m "v1.0.0-rc.1" <commit>
git push origin v1.0.0-rc.1
```

## The owner's test pass

Run it on the owner's own machine, with the data directory on the encrypted volume, on a machine where no development work or AI agents run ([`SETUP.md`](SETUP.md); THREAT_MODEL R-6). It follows [`USER_GUIDE.md`](USER_GUIDE.md): the core checks first, then optional ones.

Record each result as pass or fail. Write down problems as in [Reporting a problem](#reporting-a-problem-without-real-data), never with real figures.

### Core checks

- [ ] **Setup.** A fresh clone of the tag (`git clone --branch v1.0.0-rc.1 <repository URL>`), set up per [`SETUP.md`](SETUP.md): `make toolchain`, `make bootstrap`, `make frontend`, `make run DATA_DIR=…`. The page says "Connected to Bitcoin Core (main)." The install steps compare the clone with `origin/main`: if `main` has changed its dependency or toolchain files since the tag, they refuse, so run this soon after tagging.
- [ ] **History in** ([guide §1](USER_GUIDE.md#1-getting-your-history-in)). Your wallets imported (descriptors or addresses), each with a tracking start under Coin tracing. Exchange accounts added and their records entered under Events (by hand: no CSV import in v1). The first sync finishes: every address "scanned" in Holdings. On a hard drive the first sync can take a long time. Balances match your wallet software.
- [ ] **Tags** ([guide §2](USER_GUIDE.md#2-tags-who-owns-what)). Exchange deposit addresses tagged from the graph; a mixing transaction marked, if you have one. Tags survive a Refresh.
- [ ] **Clusters and linkage** ([guide §3](USER_GUIDE.md#3-clusters-and-linkage-who-can-link-your-coins)). Co-spend suggestions accepted or rejected. The sell planner's groups match what you know of who can link which coins.
- [ ] **Capital gains** ([guide §5](USER_GUIDE.md#5-capital-gains)). For a year whose figures you know, the reports' blocking items worked through, then the year summary's realized gains compared against a trusted source (an earlier return, a broker's statement).
- [ ] **One price refresh** ([guide §6](USER_GUIDE.md#6-prices)) on the route you chose, that ends with "The refresh finished." (every source answered). **Record it on issue #648:** the date, the route (Tor/SOCKS5 or direct), and that every source answered. No prices, amounts or addresses.
- [ ] **Quit and relaunch.** Quit from the page, start again with `make run`: your wallets, events, tags and tracking starts are all still there.

### Optional checks

- [ ] Coin tracing in depth: links for purchases received after a tracking start; transfers between your wallets keep their lots.
- [ ] Each report for that year (Form 8949, income, year summary, lots held, audit trail) compared in detail.
- [ ] Exports: "Save to the data folder" puts the file in `exports/` inside the data directory, on the volume.
- [ ] Offline mode: with Core stopped, the app starts in offline mode, shows what it has, and refreshes prices.
- [ ] macOS, if used: the `--confirm-encrypted-volume` step from SETUP.

## Reporting a problem without real data

Agents never see real data, so a report must make sense without it:

- **The screen and section** (for example "Reports, Year summary").
- **What you did** (the button, the kind of event, the order of steps).
- **What you expected, and what happened**, with the exact error text, after removing every amount, address, transaction ID, xpub and label.
- Whether it happens every time.

The agent then reproduces it on regtest or with synthetic data, and fixes it.

## Fixes and further candidates

- Each fix goes in as a normal pull request, reviewed and merged like any other.
- After a round of fixes, the owner tags the next candidate: `v1.0.0-rc.2`, `v1.0.0-rc.3`, …, and repeats the test pass.
- When a candidate passes with no blocking problems, the owner sets the version to 1.0.0 and tags `v1.0.0` on that code.
