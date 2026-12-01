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

/** A confirmed spend the harness made for the graph to expand (e2e/harness/spend.py, #494): block 1's
 * coinbase output (`funding`, "txid:vout", to a script no wallet imports) and the transaction that spent it. */
export type HarnessSpend = { funding: string; spending_txid: string };

export type Started = {
  proc: ChildProcessWithoutNullStreams;
  launchFile: string;
  port: number;
  workdir: string;
  spend?: HarnessSpend;
};

/** The harness's regtest node mines its first 101 blocks to this public test address
 * (P2WSH(OP_TRUE), e2e/harness/regtest.py): 101 coinbase outputs of 50 BTC each. */
export const MINED_TO = "bcrt1qft5p2uhsdcdc3l2ua4ap5qqfg4pjaqlp250x7us7a8qqhrxrxfsqseac85";

/** `withSpend`: the chain also holds a confirmed spend (`Started.spend`), and ends one block later. */
export async function startApp(options: { withSpend?: boolean } = {}): Promise<Started> {
  if (!python) throw new Error("COINACCT_E2E_PYTHON is not set: run the E2E tests with `make e2e`");
  const workdir = mkdtempSync(join(tmpdir(), "coinacct-e2e-"));
  const args = ["-m", "harness.app_under_test", workdir, ...(options.withSpend ? ["--with-spend"] : [])];
  const proc = spawn(python, args, {
    cwd: join(root, "e2e"),
    env: {
      PATH: "/usr/bin:/bin",
      HOME: workdir,
      PYTHONPATH: [join(root, "e2e"), join(root, "backend")].join(":"),
      PYTHONDONTWRITEBYTECODE: "1",
    },
  });
  try {
    const line: string = await new Promise((done, fail) => {
      const lines = createInterface({ input: proc.stdout });
      lines.once("line", done);
      proc.once("exit", (code) => fail(new Error(`the harness exited (${code}) before the app served`)));
    });
    const info = JSON.parse(line) as { launch_file?: string; port?: number; error?: string; spend?: HarnessSpend };
    if (!info.launch_file || !info.port) throw new Error(info.error ?? `unexpected harness output: ${line}`);
    if (options.withSpend && !info.spend) throw new Error(`the harness made no spend: ${line}`);
    return { proc, launchFile: info.launch_file, port: info.port, workdir, spend: info.spend };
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
