---
status: proposed
date: 2026-11-30
deciders: repository owner (human), drafted by Claude Code
---

# 0049: Prebuilt native-code wheels for mutmut's dependencies

## Context and Problem Statement

ENGINEERING §3.4 requires `mutmut` runs on `tax/` and `doxx/`, but `mutmut` was never set up (#499). The owner's decision on #492 keeps M4 open until it is set up and a full run is clean.

`mutmut` is pure Python, but three of its dependencies ship compiled code. Checked against the wheels `uv.lock` pins, on 2026-11-30:

| Package (version) | Publisher | Native part | Required by |
|---|---|---|---|
| `libcst` 1.8.6 | Instagram/Meta's LibCST project | `libcst/native.*.so`, a Rust parser extension | `mutmut` (it parses and rewrites the code it mutates) |
| `setproctitle` 1.3.8 | the `setproctitle` project | `setproctitle/_setproctitle.*.so`, a C extension | `mutmut` (it names each mutant's process) |
| `pyyaml-ft` 8.0.0 | the PyYAML project's free-threading fork | `yaml_ft/_yaml.*.so`, a C extension | `libcst` |

ADR 0024 allows prebuilt native wheels for four named development tools, and for the native packages those tools' **own** projects publish for them. These three come from other projects, so ADR 0024 says they need their own ADR.

**Supported platforms.** ADR 0003 supports Linux and macOS, and the pinned toolchain (`scripts/toolchain.lock`) includes macOS on Intel (`darwin-x86_64`). Meanwhile `no-build = true` (ADR 0013) refuses sdists. `mutmut` 3.8.0 and later require `libcst` 1.9.0 or later, and `libcst` 1.9.0 publishes no macOS x86_64 wheel, so with them the whole dev group couldn't install on an Intel Mac. `mutmut` 3.7.0 accepts `libcst` 1.8.5 or later, and `libcst` 1.8.6 has CPython 3.13 wheels for every platform the toolchain supports (Linux glibc and musl, x86_64 and aarch64; macOS x86_64 and arm64).

## Considered Options

1. **Allow these three prebuilt native wheels, as `mutmut`'s dependencies, in the dev group only:** `mutmut` 3.7.0 with `libcst` pinned at 1.8.6, so every supported platform keeps a wheel.
2. **The newest `mutmut` (3.8.x) with `libcst` 1.9.0**, and drop Intel Macs from the dev group. That would leave a supported platform without a dev environment.
3. **Build `libcst` from its sdist on Intel Macs.** That breaks `no-build` (ADR 0013), the control against install-time execution.
4. **Don't set `mutmut` up; amend ENGINEERING §3.4.** This is #492's option (c), which the owner declined in favour of (b).
5. **`cosmic-ray`** instead. It needs a session database and its own worker setup, and §3.4 is written around `mutmut`. Its dependencies would need the same vetting.

## Decision Outcome

Chosen option: **1**. Prebuilt native-code wheels are allowed for **`libcst`, `setproctitle` and `pyyaml-ft`**, only as dependencies of `mutmut`, as **development dependencies only** (the `dev` group, never imported by `backend/coinacct`).

- **`libcst` is pinned directly** in the dev group, to a version with a wheel for every platform the toolchain supports. A `mutmut` or `libcst` bump that would lose a platform's wheel is refused, not worked around. Relaxing `no-build` is **not** the remedy.
- Everything ADR 0024 keeps still applies:
  - each version is proposed in its own PR, past the 7-day cooldown
  - the Socket report and the human's approval of the lockfile diff
  - `no-build = true`
  - the lockfile policy check
  - the `.pth` allowlist check after every install
- Any **other** native-code dependency still needs its own ADR.

### Consequences

- Good: §3.4's mutation runs can happen, which is what M4's close waits on.
- Good: the boundary is explicit. These three packages, only for `mutmut`, development only, prebuilt only, on every supported platform.
- Bad: their compiled parts are trust-on-publisher, like ADR 0024's. They are installed on the development machine (R-6), and run only during `make mutation`: nothing else imports them.
- Bad: `mutmut` stays on 3.7.0 until a `libcst` release with an Intel Mac wheel allows a newer one.
- Bad: a later `libcst` or `mutmut` version could add a native dependency from yet another publisher. Each bump goes through §2.4 again, and the reviewer should look for that.

## References

- ENGINEERING §2.2, §2.4, §3.4, §4.1
- ADR 0003 (supported platforms), ADR 0013 (supply-chain policy), ADR 0024 (native code for four development tools)
- THREAT_MODEL T-601, R-6
- `docs/DEPENDENCIES.md`, the `mutmut` and `libcst` rows
- #499, #492 (the owner's option b)
