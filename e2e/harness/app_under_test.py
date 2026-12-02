"""The app under test for the E2E specs (ENGINEERING §3.1): a regtest node set up as the app requires,
and the real launcher against it, exactly as a user starts it but with `--no-browser`, under the
network guard (`harness.net_guard`), which logs any non-loopback traffic to `<workdir>/net-guard.log`.

Run as `python -m harness.app_under_test <workdir>` (with `e2e/` and `backend/` on PYTHONPATH). It prints
one JSON line, `{"launch_file": "...", "port": N}`, once the app serves (with `--with-deposit`, also
`"deposit"`: a wallet's coin and its deposit to an exchange, on a chain with fixed block times, from
`harness.deposit`; with `--with-cospend`, also `"cospend"`: a transaction spending a wallet's coin with two
others, from `harness.cospend`; with `--with-payment`, also `"payment"`: a wallet's payment to an exchange
with change, and the exchange's payment to the wallet, from `harness.payment`; with `--with-cluster`, also
`"cluster"`: a common-input cluster and a likely mix, from `harness.cluster`; with `--with-unconfirmed`,
also `"unconfirmed"`: a co-spend of a wallet's coin left in the mempool, from `harness.unconfirmed`; with
`--with-reorg`, also `"reorg"`: a confirmed co-spend of a wallet's coin, from `harness.reorg`, and then the
harness reads one line from stdin, `reorg`, makes the reorg `harness.reorg.reorg` describes, and prints
`{"reorged": {...}}` with the new tip, or `{"error": ...}`), then waits until the launcher exits (the spec
quits it through the UI) and exits with the launcher's status. On SIGTERM it stops the launcher and the
node.
Synthetic regtest data only.
"""

from __future__ import annotations

import json
import re
import signal
import subprocess
import sys
import threading
from pathlib import Path
from types import FrameType

from harness import reorg
from harness.cluster import mine_with_cluster
from harness.cospend import mine_with_cospend
from harness.deposit import mine_with_deposit
from harness.payment import mine_with_payment
from harness.regtest import RegtestNode, regtest_node
from harness.unconfirmed import mine_with_unconfirmed

E2E = Path(__file__).resolve().parents[1]
BACKEND = E2E.parent / "backend"
NET_LOG = "net-guard.log"  # in the workdir: harness.net_guard's record, read by the specs (#494)
ANNOUNCE = re.compile(r"coinacct: launch file (.+)\n")
URL = re.compile(r"http://127\.0\.0\.1:(\d+)/#bootstrap=")


def _serve_reorg(node: RegtestNode, chain: reorg.ReorgChain) -> None:
    """Wait for the spec's `reorg` line on stdin, make the reorg once, and answer on stdout."""
    request = sys.stdin.readline()
    if request != "reorg\n":
        announce({"error": "the harness takes one request, `reorg`"})
        return
    try:
        done = reorg.reorg(node, chain)
    except Exception as err:  # every failure must answer, or the spec waits for nothing
        announce({"error": f"the reorg failed: {type(err).__name__}: {err}"})
        return
    announce({"reorged": {"tip_height": done.tip_height, "cospend_block": done.cospend_block}})


def announce(info: dict[str, object]) -> None:
    """The one line the spec reads (stdout is a pipe, so flush it)."""
    sys.stdout.write(json.dumps(info) + "\n")
    sys.stdout.flush()


CHAINS = (
    "--with-deposit",
    "--with-cospend",
    "--with-payment",
    "--with-cluster",
    "--with-unconfirmed",
    "--with-reorg",
)  # the optional chain, at most one


def main(workdir: Path, *, chain: str | None = None) -> int:
    if chain is not None and chain not in CHAINS:
        raise ValueError(f"unknown chain {chain!r}: one of {', '.join(CHAINS)}, or none")
    workdir.mkdir(parents=True, exist_ok=True)
    data = workdir / "data"
    data.mkdir(mode=0o700)
    with regtest_node(workdir / "regtest") as node:
        deposit = mine_with_deposit(node) if chain == "--with-deposit" else None
        cospend = mine_with_cospend(node) if chain == "--with-cospend" else None
        payment = mine_with_payment(node) if chain == "--with-payment" else None
        cluster = mine_with_cluster(node) if chain == "--with-cluster" else None
        unconfirmed = mine_with_unconfirmed(node) if chain == "--with-unconfirmed" else None
        reorged = reorg.mine_with_reorg(node) if chain == "--with-reorg" else None
        if chain is None:
            node.mine(101)
        config = data / "config.toml"
        config.write_text(
            f'[rpc]\nhost = "127.0.0.1"\nport = {node.port}\n'
            f'user = "{node.app_user}"\npassword = "{node.app_password}"\n'
        )
        config.chmod(0o600)
        launcher = subprocess.Popen(  # noqa: S603 - fixed argv; this interpreter
            [
                sys.executable,
                "-m",
                "harness.net_guard",  # the launcher, under the network guard
                str(workdir / NET_LOG),
                "--data-dir",
                str(data),
                "--allow-unencrypted-storage",
                "--no-browser",
            ],
            stdin=subprocess.DEVNULL,  # the spec's requests are the harness's alone
            stdout=subprocess.PIPE,
            text=True,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(workdir),
                "PYTHONPATH": f"{E2E}:{BACKEND}",
                "PYTHONDONTWRITEBYTECODE": "1",  # the pinned Python's tree is verified (Makefile)
            },
        )

        def stop(signum: int, frame: FrameType | None) -> None:
            launcher.terminate()

        signal.signal(signal.SIGTERM, stop)
        assert launcher.stdout is not None
        match = ANNOUNCE.fullmatch(launcher.stdout.readline())
        if match is None:
            launcher.kill()
            announce({"error": "the launcher announced no launch file"})
            return 2
        launch_file = Path(match.group(1))
        port = URL.search(launch_file.read_text())
        info: dict[str, object] = {
            "launch_file": str(launch_file),
            "port": int(port.group(1)) if port else None,
        }
        if deposit is not None:
            info["deposit"] = {
                "coinbase_txid": deposit.coinbase_txid,
                "funding_txid": deposit.funding_txid,
                "deposit_txid": deposit.deposit_txid,
                "funded_at": deposit.funded_at.isoformat(),
                "deposited_at": deposit.deposited_at.isoformat(),
                "wallet_address": deposit.wallet_address,
                "exchange_address": deposit.exchange_address,
            }
        if cospend is not None:
            info["cospend"] = {
                "funding_txid": cospend.funding_txid,
                "cospend_txid": cospend.cospend_txid,
                "owned_address": cospend.owned_address,
                "tagged_address": cospend.tagged_address,
                "unknown_address": cospend.unknown_address,
            }
        if payment is not None:
            info["payment"] = {
                "funding_txid": payment.funding_txid,
                "payment_txid": payment.payment_txid,
                "receipt_txid": payment.receipt_txid,
                "payer_address": payment.payer_address,
                "change_address": payment.change_address,
                "received_address": payment.received_address,
                "exchange_address": payment.exchange_address,
            }
        if cluster is not None:
            info["cluster"] = {
                "funding_txid": cluster.funding_txid,
                "payment_txid": cluster.payment_txid,
                "cospend_txid": cluster.cospend_txid,
                "mix_txid": cluster.mix_txid,
                "a_address": cluster.a_address,
                "b_address": cluster.b_address,
                "d_address": cluster.d_address,
                "exchange_address": cluster.exchange_address,
            }
        if unconfirmed is not None:
            info["unconfirmed"] = {
                "funding_txid": unconfirmed.funding_txid,
                "cospend_txid": unconfirmed.cospend_txid,
                "wallet_address": unconfirmed.wallet_address,
                "unknown_address": unconfirmed.unknown_address,
            }
        if reorged is not None:
            info["reorg"] = {
                "tip_height": reorg.TIP_BEFORE,
                "funding_txid": reorged.funding_txid,
                "cospend_txid": reorged.cospend_txid,
                "cospend_block": reorged.cospend_block,
                "wallet_address": reorged.wallet_address,
                "unknown_address": reorged.unknown_address,
            }
        announce(info)
        if reorged is not None:  # the spec's one request, while the app runs (a daemon: it ends with us)
            threading.Thread(target=_serve_reorg, args=(node, reorged), daemon=True).start()
        return launcher.wait()


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[2:] not in ([], *([c] for c in CHAINS)):
        sys.exit(f"usage: python -m harness.app_under_test <workdir> [{' | '.join(CHAINS)}]")
    sys.exit(main(Path(sys.argv[1]), chain=sys.argv[2] if len(sys.argv) > 2 else None))
