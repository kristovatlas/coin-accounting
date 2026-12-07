// Shared E2E helpers (not a spec): start the app under test against regtest, stop it and remove its
// workdir, and collect CSP violations (ENGINEERING §3.1). Synthetic regtest data only.
import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { createInterface } from "node:readline";

import { expect, type Page } from "@playwright/test";

const python = process.env.COINACCT_E2E_PYTHON;
const root = resolve(__dirname, "..", "..");

/** A wallet's coin and its deposit to an exchange, which the harness made (e2e/harness/deposit.py, #494).
 * The funding transaction spends block 1's coinbase (`coinbase_txid`) and pays `wallet_address` at
 * output 0, in a block at `funded_at`; the deposit spends that coin and pays `exchange_address` at
 * output 0, in a block at `deposited_at` (ISO times, UTC). */
export type HarnessDeposit = {
  coinbase_txid: string;
  funding_txid: string;
  deposit_txid: string;
  funded_at: string;
  deposited_at: string;
  wallet_address: string;
  exchange_address: string;
};

const TXID = /^[0-9a-f]{64}$/;
const ADDRESS = /^bcrt1[02-9ac-hj-np-z]{8,87}$/;
const ISO_UTC = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$/;

/** The harness's deposit, checked before a spec types it into the UI or a selector. */
function checkedDeposit(value: unknown): HarnessDeposit {
  const d = value as Partial<Record<keyof HarnessDeposit, unknown>> | null;
  const ok =
    typeof d === "object" &&
    d !== null &&
    [d.coinbase_txid, d.funding_txid, d.deposit_txid].every((t) => typeof t === "string" && TXID.test(t)) &&
    [d.funded_at, d.deposited_at].every((t) => typeof t === "string" && ISO_UTC.test(t)) &&
    [d.wallet_address, d.exchange_address].every((a) => typeof a === "string" && ADDRESS.test(a)) &&
    new Set([d.coinbase_txid, d.funding_txid, d.deposit_txid]).size === 3 &&
    d.wallet_address !== d.exchange_address;
  if (!ok) throw new Error(`unexpected harness deposit: ${JSON.stringify(value)}`);
  return d as HarnessDeposit;
}

/** A transaction spending three coins together, which the harness made (e2e/harness/cospend.py, #411):
 * the funding transaction pays `owned_address`, `tagged_address` and `unknown_address` at outputs 0, 1
 * and 2, and `cospend_txid` spends all three. */
export type HarnessCoSpend = {
  funding_txid: string;
  cospend_txid: string;
  owned_address: string;
  tagged_address: string;
  unknown_address: string;
};

/** The harness's co-spend, checked before a spec types it into the UI or a selector. */
function checkedCoSpend(value: unknown): HarnessCoSpend {
  const c = value as Partial<Record<keyof HarnessCoSpend, unknown>> | null;
  const addresses = c === null || typeof c !== "object" ? [] : [c.owned_address, c.tagged_address, c.unknown_address];
  const ok =
    typeof c === "object" &&
    c !== null &&
    [c.funding_txid, c.cospend_txid].every((t) => typeof t === "string" && TXID.test(t)) &&
    c.funding_txid !== c.cospend_txid &&
    addresses.every((a) => typeof a === "string" && ADDRESS.test(a)) &&
    new Set(addresses).size === 3;
  if (!ok) throw new Error(`unexpected harness co-spend: ${JSON.stringify(value)}`);
  return c as HarnessCoSpend;
}

/** A payment and a receipt, which the harness made (e2e/harness/payment.py, #611): the funding pays
 * `payer_address` and `exchange_address` at outputs 0 and 1; `payment_txid` spends the payer's coin to
 * the exchange (output 0) and `change_address` (output 1); `receipt_txid` spends the exchange's funded
 * coin to `received_address` (output 0). */
export type HarnessPayment = {
  funding_txid: string;
  payment_txid: string;
  receipt_txid: string;
  payer_address: string;
  change_address: string;
  received_address: string;
  exchange_address: string;
};

/** The harness's payment chain, checked before a spec types it into the UI or a selector. */
function checkedPayment(value: unknown): HarnessPayment {
  const p = value as Partial<Record<keyof HarnessPayment, unknown>> | null;
  const txids = p === null || typeof p !== "object" ? [] : [p.funding_txid, p.payment_txid, p.receipt_txid];
  const addresses =
    p === null || typeof p !== "object"
      ? []
      : [p.payer_address, p.change_address, p.received_address, p.exchange_address];
  const ok =
    txids.length === 3 &&
    txids.every((t) => typeof t === "string" && TXID.test(t)) &&
    new Set(txids).size === 3 &&
    addresses.every((a) => typeof a === "string" && ADDRESS.test(a)) &&
    new Set(addresses).size === 4;
  if (!ok) throw new Error(`unexpected harness payment: ${JSON.stringify(value)}`);
  return p as HarnessPayment;
}

/** A common-input cluster and a likely mix, which the harness made (e2e/harness/cluster.py, #611): the
 * funding pays coins at `a_address` (outputs 0, 1, 4), at `b_address` (2, 3) and one nobody records
 * (5); `payment_txid` spends A's first coin to `exchange_address`; `cospend_txid` spends A's second coin
 * with B's first; `mix_txid` spends A's third coin with the unrecorded one into three outputs of one
 * value, the first to `d_address`. */
export type HarnessCluster = {
  funding_txid: string;
  payment_txid: string;
  cospend_txid: string;
  mix_txid: string;
  a_address: string;
  b_address: string;
  d_address: string;
  exchange_address: string;
};

/** The harness's cluster chain, checked before a spec types it into the UI or a selector. */
function checkedCluster(value: unknown): HarnessCluster {
  const c = value as Partial<Record<keyof HarnessCluster, unknown>> | null;
  const txids = c === null || typeof c !== "object" ? [] : [c.funding_txid, c.payment_txid, c.cospend_txid, c.mix_txid];
  const addresses =
    c === null || typeof c !== "object"
      ? []
      : [c.a_address, c.b_address, c.d_address, c.exchange_address];
  const ok =
    txids.length === 4 &&
    txids.every((t) => typeof t === "string" && TXID.test(t)) &&
    new Set(txids).size === 4 &&
    addresses.every((a) => typeof a === "string" && ADDRESS.test(a)) &&
    new Set(addresses).size === 4;
  if (!ok) throw new Error(`unexpected harness cluster: ${JSON.stringify(value)}`);
  return c as HarnessCluster;
}

/** An unconfirmed co-spend, which the harness made (e2e/harness/unconfirmed.py, #611): the funding pays
 * `wallet_address` (output 0) and `unknown_address` (1), confirmed; `cospend_txid` spends both and stays
 * in the node's mempool. */
export type HarnessUnconfirmed = {
  funding_txid: string;
  cospend_txid: string;
  wallet_address: string;
  unknown_address: string;
};

/** The harness's unconfirmed chain, checked before a spec types it into the UI or a selector. */
function checkedUnconfirmed(value: unknown): HarnessUnconfirmed {
  const u = value as Partial<Record<keyof HarnessUnconfirmed, unknown>> | null;
  const ok =
    u !== null &&
    typeof u === "object" &&
    [u.funding_txid, u.cospend_txid].every((t) => typeof t === "string" && TXID.test(t)) &&
    u.funding_txid !== u.cospend_txid &&
    [u.wallet_address, u.unknown_address].every((a) => typeof a === "string" && ADDRESS.test(a)) &&
    u.wallet_address !== u.unknown_address;
  if (!ok) throw new Error(`unexpected harness unconfirmed chain: ${JSON.stringify(value)}`);
  return u as HarnessUnconfirmed;
}

/** A confirmed co-spend a reorg will remove, which the harness made (e2e/harness/reorg.py, #611): the
 * funding pays `wallet_address` (output 0) and `unknown_address` (1); `cospend_txid` spends both, in
 * block `cospend_block` until the spec asks for the reorg (`Started.requestReorg`). */
export type HarnessReorg = {
  tip_height: number; // before the reorg
  funding_txid: string;
  cospend_txid: string;
  cospend_block: string;
  wallet_address: string;
  unknown_address: string;
};

/** The harness's reorg chain, checked before a spec types it into the UI or a selector. */
function checkedReorg(value: unknown): HarnessReorg {
  const r = value as Partial<Record<keyof HarnessReorg, unknown>> | null;
  const hashes = r === null || typeof r !== "object" ? [] : [r.funding_txid, r.cospend_txid, r.cospend_block];
  const ok =
    hashes.length === 3 &&
    hashes.every((t) => typeof t === "string" && TXID.test(t)) &&
    new Set(hashes).size === 3 &&
    r !== null &&
    [r.wallet_address, r.unknown_address].every((a) => typeof a === "string" && ADDRESS.test(a)) &&
    r.wallet_address !== r.unknown_address &&
    typeof r.tip_height === "number" &&
    Number.isInteger(r.tip_height);
  if (!ok) throw new Error(`unexpected harness reorg chain: ${JSON.stringify(value)}`);
  return r as HarnessReorg;
}

/** The harness's answer to a reorg: the new tip, and the block that confirms the co-spend again. */
export type Reorged = { tip_height: number; cospend_block: string };

function checkedReorged(value: unknown, before: HarnessReorg): Reorged {
  const r = value as Partial<Record<keyof Reorged, unknown>> | null;
  const ok =
    r !== null &&
    typeof r === "object" &&
    typeof r.tip_height === "number" &&
    Number.isInteger(r.tip_height) &&
    r.tip_height > before.tip_height && // a reorg to a longer chain
    typeof r.cospend_block === "string" &&
    TXID.test(r.cospend_block) &&
    r.cospend_block !== before.cospend_block;
  if (!ok) throw new Error(`unexpected harness reorg answer: ${JSON.stringify(value)}`);
  return r as Reorged;
}

export type Started = {
  proc: ChildProcessWithoutNullStreams;
  launchFile: string;
  port: number;
  workdir: string;
  deposit?: HarnessDeposit;
  cospend?: HarnessCoSpend;
  payment?: HarnessPayment;
  cluster?: HarnessCluster;
  unconfirmed?: HarnessUnconfirmed;
  reorg?: HarnessReorg;
  /** With `withReorg`: ask the harness for the reorg (once), and wait for its answer. */
  requestReorg?: () => Promise<Reorged>;
};

/** The harness's regtest node mines its first 101 blocks to this public test address
 * (P2WSH(OP_TRUE), e2e/harness/regtest.py): 101 coinbase outputs of 50 BTC each. With `withDeposit`,
 * `withCoSpend`, `withPayment`, `withCluster`, `withUnconfirmed` or `withReorg`, only blocks 2 to 101
 * (block 1 and every block after 101 pay a script no spec imports). */
export const MINED_TO = "bcrt1qft5p2uhsdcdc3l2ua4ap5qqfg4pjaqlp250x7us7a8qqhrxrxfsqseac85";

/** `withDeposit`: the chain also holds a wallet's coin and its deposit to an exchange, with fixed block
 * times (`Started.deposit`, e2e/harness/deposit.py). `withCoSpend`: it holds three coins spent together
 * (`Started.cospend`, e2e/harness/cospend.py). `withPayment`: a wallet's payment to an exchange with
 * change, and the exchange's payment to the wallet (`Started.payment`, e2e/harness/payment.py).
 * `withCluster`: a common-input cluster and a likely mix (`Started.cluster`, e2e/harness/cluster.py).
 * `withUnconfirmed`: a co-spend left in the mempool (`Started.unconfirmed`, e2e/harness/unconfirmed.py).
 * `withReorg`: a confirmed co-spend, and a reorg the spec requests (`Started.reorg`,
 * `Started.requestReorg`, e2e/harness/reorg.py). At most one of them. */
export async function startApp(
  options: {
    withDeposit?: boolean;
    withCoSpend?: boolean;
    withPayment?: boolean;
    withCluster?: boolean;
    withUnconfirmed?: boolean;
    withReorg?: boolean;
  } = {},
): Promise<Started> {
  if (!python) throw new Error("COINACCT_E2E_PYTHON is not set: run the E2E tests with `make e2e`");
  const chains = [
    options.withDeposit,
    options.withCoSpend,
    options.withPayment,
    options.withCluster,
    options.withUnconfirmed,
    options.withReorg,
  ];
  if (chains.filter(Boolean).length > 1) {
    throw new Error(
      "the harness makes one chain: a deposit, a co-spend, a payment, a cluster, an unconfirmed co-spend or a reorg",
    );
  }
  const workdir = mkdtempSync(join(tmpdir(), "coinacct-e2e-"));
  const chain = options.withDeposit
    ? ["--with-deposit"]
    : options.withCoSpend
      ? ["--with-cospend"]
      : options.withPayment
        ? ["--with-payment"]
        : options.withCluster
          ? ["--with-cluster"]
          : options.withUnconfirmed
            ? ["--with-unconfirmed"]
            : options.withReorg
              ? ["--with-reorg"]
              : [];
  const args = ["-m", "harness.app_under_test", workdir, ...chain];
  const proc = spawn(python, args, {
    cwd: join(root, "e2e"),
    env: {
      PATH: "/usr/bin:/bin",
      HOME: workdir,
      PYTHONPATH: [join(root, "e2e"), join(root, "backend")].join(":"),
      PYTHONDONTWRITEBYTECODE: "1",
    },
  });
  // A failed write to the harness (it has exited) is reported where it is made (`requestReorg`); unheard,
  // the stream's error event would crash the worker.
  proc.stdin.on("error", () => undefined);
  try {
    // The harness's lines, read in order: the first announces the app; a reorg's answer comes later.
    const lines = createInterface({ input: proc.stdout });
    const queued: string[] = [];
    const waiting: { done: (line: string) => void; fail: (error: Error) => void }[] = [];
    let closed = false;
    lines.on("line", (l) => {
      const next = waiting.shift();
      if (next) next.done(l);
      else queued.push(l);
    });
    lines.on("close", () => {
      closed = true; // its output ended: no line will come for anyone still waiting
      for (const w of waiting.splice(0)) w.fail(new Error("the harness's output ended"));
    });
    const nextLine = (what: string, timeoutMs?: number): Promise<string> =>
      new Promise((done, fail) => {
        const ready = queued.shift();
        if (ready !== undefined) return done(ready);
        if (closed || proc.exitCode !== null || proc.signalCode !== null) {
          return fail(new Error(`the harness ended (${proc.exitCode ?? proc.signalCode}) before ${what}`));
        }
        let timer: ReturnType<typeof setTimeout> | undefined;
        const entry = {
          done: (l: string) => {
            clearTimeout(timer);
            done(l);
          },
          fail: (error: Error) => {
            clearTimeout(timer);
            fail(new Error(`${error.message} before ${what}`));
          },
        };
        if (timeoutMs !== undefined) {
          timer = setTimeout(() => {
            waiting.splice(waiting.indexOf(entry), 1); // a later line isn't this one's
            fail(new Error(`the harness gave no line within ${timeoutMs} ms for ${what}`));
          }, timeoutMs);
        }
        waiting.push(entry);
      });
    const line = await nextLine("the app served");
    const info = JSON.parse(line) as {
      launch_file?: string;
      port?: number;
      error?: string;
      deposit?: unknown;
      cospend?: unknown;
      payment?: unknown;
      cluster?: unknown;
      unconfirmed?: unknown;
      reorg?: unknown;
    };
    if (!info.launch_file || !info.port) throw new Error(info.error ?? `unexpected harness output: ${line}`);
    const deposit = options.withDeposit ? checkedDeposit(info.deposit) : undefined;
    const cospend = options.withCoSpend ? checkedCoSpend(info.cospend) : undefined;
    const payment = options.withPayment ? checkedPayment(info.payment) : undefined;
    const cluster = options.withCluster ? checkedCluster(info.cluster) : undefined;
    const unconfirmed = options.withUnconfirmed ? checkedUnconfirmed(info.unconfirmed) : undefined;
    const reorg = options.withReorg ? checkedReorg(info.reorg) : undefined;
    let requested = false;
    const requestReorg = reorg
      ? async (): Promise<Reorged> => {
          if (requested) throw new Error("the harness makes one reorg");
          requested = true;
          const answer = nextLine("the reorg's answer", 60_000);
          answer.catch(() => undefined); // a failed write throws below; this answer then goes unread
          await new Promise<void>((done, fail) =>
            proc.stdin.write("reorg\n", (error) => (error ? fail(error) : done())),
          );
          const reply = JSON.parse(await answer) as { reorged?: unknown; error?: string };
          if (reply.reorged === undefined) throw new Error(reply.error ?? "the harness made no reorg");
          return checkedReorged(reply.reorged, reorg);
        }
      : undefined;
    return {
      proc,
      launchFile: info.launch_file,
      port: info.port,
      workdir,
      deposit,
      cospend,
      payment,
      cluster,
      unconfirmed,
      reorg,
      requestReorg,
    };
  } catch (error) {
    await stop({ proc, launchFile: "", port: 0, workdir }, false);
    throw error;
  }
}

/** Stop the app (if it still runs) and remove its workdir, whose launch file held a bootstrap token.
 * It waits for the harness to exit: the harness stops the launcher and the node before it does, so
 * nothing still runs in the workdir when it is removed (a stuck teardown is the test's timeout).
 * Then, for an app that started, it fails the spec on any network guard problem, shutdown included
 * (#494): every spec runs the app under the guard. The failure is a soft assertion, so an error the
 * spec already threw is still the one reported, with this one beside it. */
export async function stop(app: Started, checkNetwork = true): Promise<void> {
  let problems: string[] = [];
  try {
    if (app.proc.exitCode === null && app.proc.signalCode === null) {
      const exited = new Promise((done) => app.proc.once("exit", done));
      app.proc.stdin.end(); // a harness waiting for a request reads EOF and stops waiting
      app.proc.kill("SIGTERM");
      await exited;
    }
    if (checkNetwork) problems = guardProblems(app.workdir, app.proc.exitCode);
  } finally {
    rmSync(app.workdir, { recursive: true, force: true });
  }
  expect.soft(problems, "the network guard (e2e/harness/net_guard.py, #494)").toEqual([]);
}

/** The harness's exit status when the guard couldn't log a finding (net_guard.WRITE_FAILED). */
export const GUARD_WRITE_FAILED = 97;

/** Everything wrong with a run as the network guard saw it: a log that is missing or never armed, a
 * finding the guard couldn't log (the app ended with GUARD_WRITE_FAILED), and each finding it logged. */
export function guardProblems(workdir: string, exitCode: number | null): string[] {
  const problems: string[] = [];
  if (exitCode === GUARD_WRITE_FAILED) problems.push("the network guard couldn't log a finding");
  let log: string;
  try {
    log = readFileSync(join(workdir, "net-guard.log"), "utf-8");
  } catch {
    return [...problems, "the network guard left no log"];
  }
  const [first, ...rest] = log.split("\n");
  if (first !== "net_guard: armed") return [...problems, "the network guard didn't arm"];
  return [...problems, ...rest.filter((line) => line !== "")];
}

/** What the network guard has recorded so far, for a check while the app runs; throws unless it armed. */
export function netFindings(app: Started): string[] {
  const problems = guardProblems(app.workdir, null);
  if (problems.some((p) => p.startsWith("the network guard "))) throw new Error(problems.join("; "));
  return problems;
}

/** Collects securitypolicyviolation events and CSP console errors; call before navigating. */
export async function watchCsp(page: Page): Promise<() => Promise<string[]>> {
  const logged: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error" && /Content Security Policy/i.test(msg.text())) logged.push(msg.text());
  });
  await page.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", (e) => {
      (window as unknown as { __csp: string[] }).__csp ??= [];
      (window as unknown as { __csp: string[] }).__csp.push(`${e.violatedDirective} ${e.blockedURI}`);
    });
  });
  return async () => [
    ...logged,
    ...(await page.evaluate(() => (window as unknown as { __csp?: string[] }).__csp ?? [])),
  ];
}

/** The tab bar's labels (frontend/src/main.tsx, #655). */
export type Tab = "Holdings" | "Import" | "Events" | "Graph" | "Coin tracing" | "Sell planner" | "Reports" | "Prices";

/** Shows a view: every view stays mounted, but only the open tab's is visible, so a spec opens the
 * tab before it touches that view. Opening the tab that is already open changes nothing. */
export async function openTab(page: Page, name: Tab): Promise<void> {
  const tab = page.getByRole("tab", { name, exact: true });
  await tab.click();
  await expect(tab).toHaveAttribute("aria-selected", "true");
}
