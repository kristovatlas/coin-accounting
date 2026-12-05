# Setting up coin-accounting

This guide covers installing and running the app on **Linux or macOS**. Once it runs, [`USER_GUIDE.md`](USER_GUIDE.md) walks through using it.

The app has three parts on your machine:

- **Your Bitcoin Core node.** The app reads all chain data from it, over *loopback* (the network connection a machine makes to itself, address `127.0.0.1`). You run and maintain the node; the app only checks its settings.
- **The app**, a small web server started from a terminal. It serves its pages to your browser on `127.0.0.1` only.
- **The data directory**, a folder on an encrypted volume. It holds everything the app writes: its database, its settings, logs, temporary files and exports.

Do this on a machine where you don't do software development or run AI coding agents. Code left in the working tree by a compromised tool would run with access to your data (THREAT_MODEL R-6).

The app is meant for a **single-user machine**. Other OS accounts on the same machine are outside the supported setup: while Core isn't running, another account could listen on Core's RPC port and receive the app's credentials and lookups (R-10).

## 1. Requirements

- **Linux** (x86_64 or arm64) or **macOS** (Apple silicon or Intel).
- **git**, **GNU make** (3.81 or newer), **bash**, and **python3 3.9 or newer** on your `PATH`. The `Makefile` uses this Python to run the repository's install and check scripts; the app itself runs on its own pinned Python 3.13.
- A browser.
- **Bitcoin Core 31.1 or newer**, set up as in step 2.
- **An encrypted volume** for the data directory (step 3).
- **No other users** on the machine (see above).
- **Swap and hibernation encrypted, or off** (THREAT_MODEL T-404): the app's memory, with your records and the RPC password, can be written there. macOS always encrypts swap, but the hibernation image is protected only with FileVault on: check with `fdesetup status` (or System Settings, Privacy & Security) and turn it on, or turn hibernation off (`sudo pmset -a hibernatemode 0`, then delete `/private/var/vm/sleepimage`). FileVault is the simpler choice. On Linux, check with `swapon --show` and your distribution's settings: swap on an encrypted volume (as with full-disk encryption), or none, and hibernation the same.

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

Also set, though the app can't check it: Core's RPC bound to loopback only (`rpcbind=127.0.0.1`, `rpcallowip=127.0.0.1`, below), since RPC has no encryption.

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

   Use a new username of its own, with just this one `rpcwhitelist` line. Core adds up repeated `rpcbind` and `rpcallowip` lines, so remove any others from `bitcoin.conf` (and from Core's command line) that would open RPC beyond `127.0.0.1`.

   `server=1` is needed only for Bitcoin-Qt; `bitcoind` serves RPC anyway. Use `127.0.0.1` in the app's `config.toml` too: `::1` works only if you also add `rpcbind=::1` and `rpcallowip=::1`.
4. **Other RPC users.** Once any `rpcwhitelist` line exists, Core gives every *other* RPC user an empty whitelist, so they can call nothing (this can include `bitcoin-cli` using Core's cookie file). If you need them to keep full access, add `rpcwhitelistdefault=0`. The app's user keeps its own whitelist either way.
5. Restart Core.

**The canary.** At start-up the app calls one harmless method that must **not** be whitelisted, `uptime`. Core must refuse it. If Core answers, the whitelist isn't active for the app's user, and the app starts in offline mode. So don't add `uptime` to the list. Each start leaves one refused-call warning naming the RPC user in Core's `debug.log`; that is expected.

Also recommended (THREAT_MODEL T-203, T-204): leave Core's REST interface off (no `rest=1`), and don't run Core with `debug=rpc` or `debug=http`, which log every call.

**On Linux, an RPC port below 1024** (R-10). Only root can listen on such a port, so another account can't stand in for Core while it is stopped. Set `rpcport=` to an unused port below 1024, use the same `port` in `config.toml`, and let `bitcoind` bind it without running as root (for example systemd's `AmbientCapabilities=CAP_NET_BIND_SERVICE`). This holds only while `sysctl net.ipv4.ip_unprivileged_port_start` is 1024, the kernel's default. Either way, start Core before the app.

### A node on another machine

The app connects only to a literal loopback address, with no override (T-202). To use a node elsewhere, open an SSH tunnel that ends on loopback, for example `ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8332:127.0.0.1:8332 <username>@<node-host>` (the leading `127.0.0.1:` keeps the tunnel on loopback, whatever ssh's `GatewayPorts` setting; `ExitOnForwardFailure` makes ssh quit if the port is already taken, rather than leave the app talking to whatever holds it), and point the app at `127.0.0.1` port `8332`. The node's own settings above still apply. Open the tunnel before you start the app. The node's machine should be single-user too: another account there could listen on its port while Core is down.

The tunnel's local port is the one R-10 is about, and binding a local port below 1024 means running `ssh` as root. With an unprivileged port such as 8332, another account on this machine could listen on it while the tunnel is down, which is one more reason for a single-user machine.

## 3. The data directory

The commands from here on contain the volume's path. Before typing the first one, set up your shell so they stay out of its history (step 5, "Your shell's history"), or use a generic mount point.

The data directory must be:

- an existing directory, **owned by you**, with **no access for group or others** (`chmod 700`)
- **not inside a git working tree** (so it can't be committed by accident)
- on **an encrypted volume** the app accepts:
  - **Linux:** the app checks the device the directory is on. It accepts a **VeraCrypt** volume mounted the usual way (through the kernel's device mapper) or a **LUKS** volume whose filesystem sits directly on the LUKS mapping (however it was unlocked). Anything else is refused, including a plain disk, `tmpfs`, btrfs subvolumes, network mounts, LVM volumes on top of LUKS (the directory's device is then the LVM volume, not the LUKS one) and VeraCrypt mounted with kernel crypto disabled.
  - **macOS:** the app can't detect VeraCrypt volumes (they mount through macFUSE or FUSE-T). Instead you confirm once that the directory is on an encrypted volume; see [step 5](#5-run-the-app). The app stores the confirmation in the directory, tied to the directory's path, device and inode. If any of these changes (you moved or copied it, or the volume came back with a new device number), start-up refuses again and you confirm again.

The app refuses an unencrypted directory. Its `--allow-unencrypted-storage` flag is only for test networks (regtest, signet, testnet) and is never accepted on mainnet.

Everything the app writes stays under the data directory: the database (`db.sqlite`, with its `db.sqlite-wal` and `db.sqlite-shm` files), `logs/coinacct.log`, `tmp/` and `exports/`. The one exception is the short-lived launch file, which on Linux goes in `$XDG_RUNTIME_DIR` (step 5). Mount points inside it are refused. Create the volume with a filesystem that has Unix permissions (ext4 on Linux, APFS or Mac OS Extended on macOS), not FAT, exFAT or NTFS, which VeraCrypt may offer by default: file modes can't protect anything there. If you do use one, it must be mounted so its files show as yours with no group or other access (for example `uid=<you>,umask=077`): `chmod` can't change them there, and the app refuses anything else. On Linux the app then logs a warning; on macOS it can't tell.

Create it, for example:

```
mkdir <volume>/coinacct
chmod 700 <volume>/coinacct
```

If the volume's top directory belongs to root (a new ext4 filesystem does), create the folder with `sudo mkdir <volume>/coinacct` and `sudo chown "$USER" <volume>/coinacct` first, then `chmod 700` it as yourself: the app refuses a directory owned by another user.

### `config.toml`

Put a file named `config.toml` in the data directory. It holds only the RPC endpoint and the app's credentials:

```toml
[rpc]
host = "127.0.0.1"
port = 8332
user = "ro-client"
password = "<password>"
```

- `host` must be a **literal loopback address**: `127.0.0.1` or `::1` (see step 2 for `::1`). Names, even `localhost`, are refused.
- `port` is Core's RPC port: 8332 on mainnet unless you changed it (`rpcport=`, or the tunnel's local port).
- `user` and `password` are the ones from step 2. The password is the plain one `rpcauth.py` printed, not the hash. Type it rather than copy it (T-109). If you do copy it, turn off any clipboard manager and clipboard sync (such as Universal Clipboard) first, and copy something else over it before turning them back on.
- Any other key or section is an error, so a typo can't silently fall back to a default.

The file must be a regular file (not a link), owned by you, on the same filesystem as the data directory, and readable by you only:

```
chmod 600 <volume>/coinacct/config.toml
```

Run it after the editor has created the file.

The file holds the password, so write it with an editor that leaves no swap, backup or undo copies outside the volume (for vim: `vim -u NONE -n -i NONE -c 'set nobackup nowritebackup noundofile' <volume>/coinacct/config.toml`, which skips your vimrc and turns off swap, backup and undo files). Don't put the password on a command line, where your shell's history would save it.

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

`make toolchain` and `make bootstrap` need the internet; `make frontend` doesn't, and neither does the app itself, except for price downloads. Both install steps refuse to run if the repository's dependency or toolchain files differ from `origin/main`, the approved versions (ENGINEERING §2.4). `make help` lists every target.

## 5. Run the app

Mount the encrypted volume, start Bitcoin Core, then, **on Linux with `$XDG_RUNTIME_DIR`** (most desktops):

```
make run DATA_DIR=<volume>/coinacct
```

**On macOS, or Linux without `$XDG_RUNTIME_DIR`, don't use that:** use the launcher command below (on Linux, the one under Browser privacy), with `--no-browser` and a private window.

You can set `COINACCT_DATA_DIR` in the environment instead of passing `DATA_DIR`. There is no default, so the app never saves the path. Your shell's history may: it is on plain disk, and the path reveals the volume. On macOS (and on Linux without `$XDG_RUNTIME_DIR`) the launch file sits in the data directory, so a normal browser window also records the volume path in its history (#116). There, start the app with `--no-browser` every time and open the launch file in a private window (below); `make run` can't pass that flag.

**Your terminal.** Its scrollback holds the RPC password `rpcauth.py` printed and paths on the volume, and some terminals save it (macOS Terminal restores window contents; iTerm2 and tmux can log). Turn off restoring and logging for this work, and clear the scrollback once you no longer need it (Cmd-K in macOS Terminal; elsewhere `clear && printf '\e[3J'`).

**Your shell's history.** To keep this command, the macOS one below and every other command with the volume's path (setup, launch, backups) out of it, do one of these:

- **bash:** run `HISTCONTROL=ignorespace` first, then start the command with a space.
- **zsh** (the macOS default): run `setopt HIST_IGNORE_SPACE` first, then start the command with a space.
- Mount the volume at a generic mount point, such as VeraCrypt's `/media/veracrypt1`, so the path reveals little.

**macOS.** Start the app directly, from the repository's top directory. The first time, add `--confirm-encrypted-volume`, which records that this directory is on an encrypted volume; use it only if it really is:

```
PYTHONPATH=backend .venv/bin/python -m coinacct.launcher --data-dir <volume>/coinacct --no-browser --confirm-encrypted-volume
```

Later starts are the same command without `--confirm-encrypted-volume`. Open the path it prints in a private window within a minute.

### What happens at start-up

1. The app checks the data directory, its volume and `config.toml`. If one is wrong, it prints `coinacct:` and the reason, and exits (see [Troubleshooting](#troubleshooting)).
2. It opens (or, the first time, creates) its database, then runs the node checks.
3. It starts its web server on `127.0.0.1`, on a port the system picks.
4. It writes a one-time **launch file**: a small HTML page holding a single-use login token. It goes in `$XDG_RUNTIME_DIR` on Linux when that is available, otherwise in the data directory. The app opens it in your default browser. If no browser opens, the terminal prints `coinacct: open this file in your browser:` and the path. The browser must open it within about a minute: the token expires 60 seconds after start-up, and the file is deleted once used or expired.
5. The page swaps the token for a session, which lasts until the app stops. It belongs to that one browser tab: reloading the tab keeps it, but another tab shows "No session. Restart the app.", and opening the launch file a second time gets "Session already claimed. Restart the app.".

The top of the page then says either **"Connected to Bitcoin Core (main)."** or **"Offline mode:"** followed by the reasons. The first time, the database is tied to the node's chain (mainnet, testnet, …); after that, a node on another chain means offline mode.

The app's screens are all on one page, in this order: Holdings, Events, Transaction graph, Sell planner, Import, Coin tracing, Reports and Prices. On the first run there is nothing to show yet. The one choice to make is under **Prices**: how the app should reach the price sources (next section). [`USER_GUIDE.md`](USER_GUIDE.md) covers the rest.

**Browser privacy.** Browser extensions can read the app's pages (T-111), so use a clean browser profile with extensions disabled, or a private window. Your browser may also keep copies of pages on plain disk (session restore, caches; R-5); a private window keeps fewer. `make run` opens your default browser. To use another profile or a private window, start the app with `--no-browser` instead, from the repository's top directory:

```
PYTHONPATH=backend .venv/bin/python -m coinacct.launcher --data-dir <volume>/coinacct --no-browser
```

It prints the launch file's path. Open that file in the profile or private window you chose, within the minute.

Anything you copy goes through the clipboard, which some clipboard managers save or sync (T-109). Avoid screen sharing and screen recording while the app is open.

## 6. Price downloads

Prices are downloaded only when you click **Refresh prices** in the Prices section, never on a timer. Before the first refresh, choose how to reach the sources:

- **Through a SOCKS5 proxy on this machine, such as Tor** (the default choice, `127.0.0.1` port `9050`, Tor's usual port). The sources see the proxy's exit: a Tor exit for Tor, or a remote proxy's address, but your own IP address for a local proxy that connects out directly. The app trusts whatever listens on that port on this machine. Install Tor and have it running on `127.0.0.1:9050` before you choose this.
- **Directly.** The sources see your IP address.

Which sources, their licences and terms are in the README's [Price data](../README.md#price-data) section.

## 7. Quitting

Quit the app cleanly in any of these ways:

- the **Quit** button at the top of the page. The page then says "Coin Accounting has stopped. You can close this tab."
- **Ctrl-C** in the terminal where it runs (or a `SIGTERM` signal)

The app then stops its server and background jobs, closes the database, deletes the launch file, empties `tmp/` and flushes its log. A second Ctrl-C forces it to stop sooner.

Quit before you dismount the volume. If the volume disappears while the app runs, the app notices within a few seconds and shuts down.

## 8. Backups

Your events, tags, tracking starts and lot choices are typed in by hand, so back them up:

1. Quit the app first, so the database is closed.
2. Copy the whole data directory (`db.sqlite` and any `db.sqlite-wal` or `db.sqlite-shm` beside it, `config.toml`, `exports/`) to **another encrypted volume** only, keeping its modes (`cp -a` or `rsync -a`, not a Finder copy). After a restore, check `chmod 700` on the directory and `chmod 600` on `config.toml`; on macOS, start once with `--confirm-encrypted-volume` again (step 5).
3. Never copy it to plain disk or to a cloud-synced folder.

Keep the volume's container file out of cloud-synced folders: the provider would hold a copy to attack offline, and see when it changes. If it must be there, dismount the volume before the sync runs, so the sync never copies a container that is changing.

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
| The browser opens but can't show the launch file ("file not found", access denied) | Often a snap or Flatpak browser, which can't read `/run/user/<uid>`. Use a browser installed from your distribution's packages, or start with `--no-browser` and open the file in one that can read it |
| No session. Restart the app. / Session already claimed. Restart the app. | The session belongs to the first tab: use that tab, or restart the app |
| coinacct: unexpected error; details are in the log on the data volume | See `logs/coinacct.log` in the data directory. To report it, follow [Reporting a problem without real data](RELEASE.md#reporting-a-problem-without-real-data); never paste or attach the log itself |
