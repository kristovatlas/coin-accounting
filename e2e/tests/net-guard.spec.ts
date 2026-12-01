// The network guard's check in the E2E teardown (e2e/tests/app.ts `guardProblems`, #494), on synthetic
// logs: no app or node is started.
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { expect, test } from "@playwright/test";

import { GUARD_WRITE_FAILED, guardProblems } from "./app";

function workdirWith(log: string | null): string {
  const workdir = mkdtempSync(join(tmpdir(), "coinacct-e2e-guard-"));
  if (log !== null) writeFileSync(join(workdir, "net-guard.log"), log, { mode: 0o600 });
  return workdir;
}

const cases: [string, string | null, number | null, string[]][] = [
  ["a clean run", "net_guard: armed\n", 0, []],
  ["a finding", "net_guard: armed\nsocket.connect to '203.0.113.7'\n", 0, ["socket.connect to '203.0.113.7'"]],
  ["two findings", "net_guard: armed\nos.fork\nsocket.getaddrinfo of 'example.com'\n", 0, ["os.fork", "socket.getaddrinfo of 'example.com'"]],
  ["no log", null, 0, ["the network guard left no log"]],
  ["an empty log", "", 0, ["the network guard didn't arm"]],
  ["a log that never armed", "socket.connect to '203.0.113.7'\n", 0, ["the network guard didn't arm"]],
  ["an armed line that isn't first", "\nnet_guard: armed\n", 0, ["the network guard didn't arm"]],
  ["a finding it couldn't log", "net_guard: armed\n", GUARD_WRITE_FAILED, ["the network guard couldn't log a finding"]],
];

for (const [name, log, exitCode, expected] of cases) {
  test(`the guard check: ${name}`, () => {
    const workdir = workdirWith(log);
    try {
      expect(guardProblems(workdir, exitCode)).toEqual(expected);
    } finally {
      rmSync(workdir, { recursive: true, force: true });
    }
  });
}
