# coin-accounting

A local web app for tracking Bitcoin coin ownership, for US cost-basis and income estimates and for privacy decisions ("which of my coins are linked to which identity-knowing party"). It reads chain data only from your own Bitcoin Core node, over loopback. What it does and why is in [`PLAN.md`](PLAN.md); how it's built and checked is in [`docs/`](docs/).

It produces estimates and records, not tax advice.

## Getting started

You need Bitcoin Core 31.1 or newer (unpruned, with three indexes and a read-only RPC user) and an encrypted volume for the app's data. [`docs/SETUP.md`](docs/SETUP.md) covers both, then installing (`make toolchain`, `make bootstrap`, `make frontend`) and running (`make run DATA_DIR=<folder on the volume>` on a Linux desktop with `$XDG_RUNTIME_DIR`; otherwise, and on macOS, the launcher command with `--no-browser` and a private window, as SETUP step 5 says). [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md) walks through using the app.

How a release is cut and tested: [`docs/RELEASE.md`](docs/RELEASE.md).

## Price data

USD prices come from [Coin Metrics](https://coinmetrics.io/)' daily reference rate, `PriceUSD` ([ADR 0039](docs/adr/0039-coin-metrics-usd-reference-rate.md)). Coin Metrics' community data is licensed under [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/): it may be used **only for non-commercial purposes**, with attribution. Using this app commercially needs a different price source or a licence from Coin Metrics.

Bitstamp's daily typical price, (high + low + close) ÷ 3, is the cross-check, and fills any day the rate lacks. The European Central Bank's reference rates convert prices into other currencies for display.

**Data sources' terms.** The app downloads prices from [Coin Metrics](https://coinmetrics.io/), [Bitstamp](https://www.bitstamp.net/) and the [European Central Bank](https://www.ecb.europa.eu/). Using the app means you agree to each source's terms, including for automated downloads and downloads over Tor. The app doesn't check this for you ([ADR 0042](docs/adr/0042-price-source-terms-are-the-users.md)).
- **Coin Metrics:** its community-API terms couldn't be found when this was written (October 2026). Its community data is under the CC BY-NC 4.0 licence above ([source](https://github.com/coinmetrics/data)).
- **How the app asks:** for privacy, its requests use a common browser User-Agent and never name the app. A source can still tell they are automated (from the TLS handshake and the fixed request pattern).
- **If a source refuses downloads over Tor,** wait and retry, or, once the CSV price upload lands, upload prices from a CSV file. Switching to a direct connection instead shows the source your IP address.
