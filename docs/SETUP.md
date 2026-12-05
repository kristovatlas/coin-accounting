# Setting up coin-accounting

This guide covers installing and running the app on **Linux or macOS**. Once it runs, [`USER_GUIDE.md`](USER_GUIDE.md) walks through using it.

The app has three parts on your machine:

- **Your Bitcoin Core node.** The app reads all chain data from it, over *loopback* (the network connection a machine makes to itself, address `127.0.0.1`). You run and maintain the node; the app only checks its settings.
- **The app**, a small web server started from a terminal. It serves its pages to your browser on `127.0.0.1` only.
- **The data directory**, a folder on an encrypted volume. It holds everything the app writes: its database, its settings, logs, temporary files and exports.

Do this on a machine where you don't do software development or run AI coding agents. Code left in the working tree by a compromised tool would run with access to your data (THREAT_MODEL R-6).

## 1. Requirements

- **Linux** (x86_64 or arm64) or **macOS** (Apple silicon or Intel).
- **git**, **GNU make** (3.81 or newer), **bash**, and **python3 3.9 or newer** on your `PATH`. The `Makefile` uses this Python only to install the app's own pinned Python 3.13.
- A browser.
- **Bitcoin Core 31.1 or newer**, set up as in step 2.
- **An encrypted volume** for the data directory (step 3).

## 2. Bitcoin Core

### Node settings

The app checks these at every start. If any check fails, it starts in **offline mode**: it serves what it already has, but makes no calls to the node until you fix the problem and restart.

| Requirement | Why |
|---|---|
| Bitcoin Core **31.1** or newer | 31.0 added the spender index; 31.1 is the tested minimum (ADR 0029) |
| **Not pruned** (no `prune=` setting, or `prune=0`) | The app reads old blocks |
| `txindex=1` | Look up any transaction |
| `blockfilterindex=1` | Find the blocks that touch your addresses (`scanblocks`) |
| `txospenderindex=1` | Find the transaction that spent an output |
| Every index **fully synced** to the node's tip | An index that lags would give incomplete answers |
| RPC on loopback only | RPC has no encryption |

Turning on an index on an existing node makes Core build it in the background, which can take a long time and needs disk space (tens of GB for `txindex`). Until it reaches the tip, the app starts in offline mode with "a required index isn't synced to the tip".

### A dedicated RPC user with a whitelist

**RPC** (remote procedure call) is how programs ask Core questions. The app gets its own RPC user, created with Core's `rpcauth` setting, and Core's `rpcwhitelist` setting limits that user to the read-only calls the app needs. The app keeps the same list on its side as a second layer (`ALLOWED_METHODS` in `backend/coinacct/rpc.py`; THREAT_MODEL T-203).

1. **Choose a generic username,** such as `ro-client`. Core writes the username into its `debug.log` when it refuses a call (see the canary below), so a name like `coinacct` would show that this app is in use.
2. **Create the credentials** with the script that ships with Bitcoin Core's source, `share/rpcauth/rpcauth.py`. Run it with your username as the argument. It prints an `rpcauth` line to add to `bitcoin.conf`, and the password to give the app. Only a salted hash of the password goes into `bitcoin.conf`.
3. **Add to `bitcoin.conf`:** the `rpcauth` line the script printed, and these lines (with your username in place of `ro-client`):

   ```
   server=1
   txindex=1
   blockfilterindex=1
   txospenderindex=1
   rpcbind=127.0.0.1
   rpcallowip=127.0.0.1
   rpcwhitelist=ro-client:getblockchaininfo,getnetworkinfo,getindexinfo,getblockcount,getbestblockhash,getblockhash,getblockheader,getblock,getrawtransaction,gettxout,gettxspendingprevout,scanblocks,getdescriptoractivity,getchaintips,deriveaddresses,getdescriptorinfo
   ```

   `server=1` is needed only for Bitcoin-Qt; `bitcoind` serves RPC anyway.
4. **Other RPC users.** Once any `rpcwhitelist` line exists, Core gives every *other* RPC user an empty whitelist, so they can call nothing (this can include `bitcoin-cli` using Core's cookie file). If you need them to keep full access, add `rpcwhitelistdefault=0`. The app's user keeps its own whitelist either way.
5. Restart Core.

**The canary.** At start-up the app calls one harmless method that must **not** be whitelisted, `uptime`. Core must refuse it. If Core answers, the whitelist isn't active for the app's user, and the app starts in offline mode. So don't add `uptime` to the list. Each start leaves one refused-call warning naming the RPC user in Core's `debug.log`; that is expected.

Also recommended (THREAT_MODEL T-203, T-204): leave Core's REST interface off (no `rest=1`), and don't run Core with `debug=rpc` or `debug=http`, which log every call.

### A node on another machine

The app connects only to a literal loopback address, with no override (T-202). To use a node elsewhere, open an SSH tunnel that ends on loopback, for example `ssh -N -L 8332:127.0.0.1:8332 <username>@<node-host>`, and point the app at `127.0.0.1` port `8332`. The node's own settings above still apply.

## 3. The data directory

The data directory must be:

- an existing directory, **owned by you**, with **no access for group or others** (`chmod 700`)
- **not inside a git working tree** (so it can't be committed by accident)
- on **an encrypted volume** the app accepts:
  - **Linux:** the app checks the device the directory is on. It accepts a **VeraCrypt** volume mounted the usual way (through the kernel's device mapper) or a **LUKS** volume opened directly with `cryptsetup`. Anything else is refused, including a plain disk, `tmpfs`, btrfs subvolumes, network mounts, LVM volumes on top of LUKS (the directory's device is then the LVM volume, not the LUKS one) and VeraCrypt mounted with kernel crypto disabled.
  - **macOS:** the app can't detect VeraCrypt volumes (they mount through macFUSE or FUSE-T). Instead you confirm once that the directory is on an encrypted volume; see [step 5](#5-run-the-app). The app stores the confirmation in the directory, tied to the directory's path, device and inode. If any of these changes (you moved or copied it, or the volume came back with a new device number), start-up refuses again and you confirm again.

The app refuses an unencrypted directory. Its `--allow-unencrypted-storage` flag is only for test networks (regtest, signet, testnet) and is never accepted on mainnet.

Everything the app writes stays under the data directory: the database (`db.sqlite`), `logs/coinacct.log`, `tmp/` and `exports/`. Mount points inside it are refused. A filesystem without Unix permissions (FAT, exFAT, NTFS) is accepted but logged as a warning, since file modes can't protect it there.

Create it, for example:

```
mkdir <volume>/coinacct
chmod 700 <volume>/coinacct
```

### `config.toml`

Put a file named `config.toml` in the data directory. It holds only the RPC endpoint and the app's credentials:

```toml
[rpc]
host = "127.0.0.1"
port = 8332
user = "ro-client"
password = "<password>"
```

- `host` must be a **literal loopback address**: `127.0.0.1` or `::1`. Names, even `localhost`, are refused.
- `port` is Core's RPC port: 8332 on mainnet unless you changed it.
- `user` and `password` are the ones from step 2. The password is the plain one `rpcauth.py` printed, not the hash.
- Any other key or section is an error, so a typo can't silently fall back to a default.

The file must be a regular file (not a link), owned by you, on the same filesystem as the data directory, and readable by you only:

```
chmod 600 <volume>/coinacct/config.toml
```

## 4. Install

From a fresh clone of the repository, in its top directory:

```
make toolchain
make bootstrap
make frontend
```

- `make toolchain` downloads the pinned package managers, Node.js and Python 3.13 into `.toolchain/`, each checked against a hash committed in the repository.
- `make bootstrap` installs the app's dependencies exactly as the lockfiles say, through Socket Firewall (ENGINEERING §2.3).
- `make frontend` builds the web pages into `frontend/dist`. Without it, the app serves a bare placeholder page instead of its screens.

These three need the internet; the app itself doesn't, except for price downloads. Both install steps refuse to run if the repository's dependency or toolchain files differ from `origin/main`, the approved versions (ENGINEERING §2.4). `make help` lists every target.

## 5. Run the app

Mount the encrypted volume, start Bitcoin Core, then:

```
make run DATA_DIR=<volume>/coinacct
```

You can set `COINACCT_DATA_DIR` in the environment instead of passing `DATA_DIR`. There is no default, so the path is never saved on plain disk.

**macOS, the first time:** `make run` can't pass the confirmation flag, so start the app once directly, from the repository's top directory:

```
PYTHONPATH=backend .venv/bin/python -m coinacct.launcher --data-dir <volume>/coinacct --confirm-encrypted-volume
```

Use it only for a directory that really is on an encrypted volume. After that, `make run` works as usual.

### What happens at start-up

1. The app checks the data directory, its volume and `config.toml`. If one is wrong, it prints `coinacct:` and the reason, and exits (see [Troubleshooting](#troubleshooting)).
2. It opens (or, the first time, creates) its database, then runs the node checks.
3. It starts its web server on `127.0.0.1`, on a port the system picks.
4. It writes a one-time **launch file**: a small HTML page holding a single-use login token. It goes in `$XDG_RUNTIME_DIR` on Linux when that is available, otherwise in the data directory. The app opens it in your default browser. If no browser opens, the terminal prints `coinacct: open this file in your browser:` and the path. The browser must open it within about a minute: the token expires 60 seconds after start-up, and the file is deleted once used or expired.
5. The page swaps the token for a session, which lasts until the app stops. It belongs to that one browser tab: reloading the tab keeps it, but another tab shows "No session. Restart the app.", and opening the launch file a second time gets "Session already claimed. Restart the app.".

The top of the page then says either **"Connected to Bitcoin Core (main)."** or **"Offline mode:"** followed by the reasons. The first time, the database is tied to the node's chain (mainnet, testnet, …); after that, a node on another chain means offline mode.

The app's screens are all on one page, in this order: Holdings, Events, Transaction graph, Sell planner, Import, Coin tracing, Reports and Prices. On the first run there is nothing to show yet. The one choice to make is under **Prices**: how the app should reach the price sources (next section). [`USER_GUIDE.md`](USER_GUIDE.md) covers the rest.

**Browser privacy.** Browser extensions can read the app's pages, so use a browser profile with no extensions, or none you don't trust (T-111). Your browser may also keep copies of pages on plain disk (session restore, caches; R-5), and anything you copy goes through the clipboard, which some clipboard managers save or sync (T-109). Avoid screen sharing and screen recording while the app is open.

## 6. Price downloads

Prices are downloaded only when you click **Refresh prices** in the Prices section, never on a timer. Before the first refresh, choose how to reach the sources:

- **Through a SOCKS5 proxy on this machine, such as Tor** (the default choice, `127.0.0.1` port `9050`, Tor's usual port). The sources see the proxy's exit, not your IP address.
- **Directly.** The sources see your IP address.

Which sources, their licences and terms are in the README's [Price data](../README.md#price-data) section.

## 7. Quitting

Quit the app cleanly in any of these ways:

- the **Quit** button at the top of the page. The page then says "Coin Accounting has stopped. You can close this tab."
- **Ctrl-C** in the terminal where it runs (or a `SIGTERM` signal)

The app then stops its server and background jobs, closes the database, deletes the launch file, empties `tmp/` and flushes its log. A second Ctrl-C forces it to stop sooner.

Quit before you dismount the volume. If the volume disappears while the app runs, the app notices within a few seconds and shuts down.

## Troubleshooting

Start-up refusals print `coinacct:` and a reason in the terminal. Node problems instead put the app in offline mode, with the reasons at the top of the page. The common ones:

| Message (shortened) | What to do |
|---|---|
| no data directory: pass --data-dir or set COINACCT_DATA_DIR | Give the path with `DATA_DIR=` or `COINACCT_DATA_DIR` |
| the data directory doesn't exist | Mount the volume, and create the directory on it |
| the data directory … is readable or writable by others: run chmod 700 on it | `chmod 700` the directory |
| the data directory is inside a git working tree | Move it out of any git repository |
| the data directory is not on a recognised encrypted volume … Put it on a VeraCrypt volume | Linux: use a VeraCrypt or LUKS volume as in step 3. macOS: confirm the volume once, as in step 5 |
| --allow-unencrypted-storage is never accepted on mainnet | That flag is for test networks only |
| … config.toml doesn't exist: create it with the [rpc] settings | Create `config.toml` as in step 3 |
| … config.toml holds the RPC password: run chmod 600 on it | `chmod 600` the file |
| … config.toml is owned by another user / isn't a regular file / is on a different filesystem | Recreate it as a plain file of yours inside the data directory |
| rpc.host must be a literal loopback address … not a name | Use `127.0.0.1` or `::1`, not `localhost` |
| rpc.host … is not a loopback address | Use an SSH tunnel to reach another machine (step 2) |
| config.toml has unknown sections or keys / [rpc] is missing: … | Fix the file to match step 3 exactly |
| Offline mode: the node can't be reached | Start Core, and check `host` and `port` |
| Offline mode: the node refused the RPC credentials | Check `user` and `password` against the `rpcauth` line |
| Offline mode: the node answered the canary call, so its rpcwhitelist isn't active | Add the `rpcwhitelist` line for this user, without `uptime`, and restart Core |
| Offline mode: the node's rpcwhitelist refuses a method the app needs | Copy the whole method list from step 2 |
| Offline mode: Bitcoin Core 31.1 or newer is required | Upgrade Core |
| Offline mode: the node is pruned | The app needs an unpruned node: remove `prune` and resync Core |
| Offline mode: a required index is not enabled | Add the missing `…index=1` setting and restart Core |
| Offline mode: a required index isn't synced to the tip | Wait for Core to finish building the index, then restart the app |
| Offline mode: the node is on a different chain than this data directory | Point the app at a node on the data directory's chain, or use another data directory |
| the launch link has expired. Restart the app. | The browser didn't open the launch file within a minute: restart the app |
| No session. Restart the app. / Session already claimed. Restart the app. | The session belongs to the first tab: use that tab, or restart the app |
| coinacct: unexpected error; details are in the log on the data volume | See `logs/coinacct.log` in the data directory; when reporting it, remove any amounts, addresses and transaction IDs |
