// The network guard's check in the E2E teardown (e2e/tests/app.ts `guardProblems`, #494), on synthetic
// logs: no app or node is started.
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { expect, test } from "@playwright/test";

import { GUARD_WRITE_FAILED, guardProblems, netFindings, type Started } from "./app";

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

// netFindings, the check a spec makes while the app still runs (#511): only the workdir is read.
function running(workdir: string): Started {
  return { workdir } as Started;
}

test("netFindings: lists the findings of an armed log", () => {
  const workdir = workdirWith("net_guard: armed\nsocket.connect to '203.0.113.7'\n");
  try {
    expect(netFindings(running(workdir))).toEqual(["socket.connect to '203.0.113.7'"]);
    writeFileSync(join(workdir, "net-guard.log"), "net_guard: armed\n", { mode: 0o600 });
    expect(netFindings(running(workdir))).toEqual([]);
  } finally {
    rmSync(workdir, { recursive: true, force: true });
  }
});

const throwing = [
  ["no log", null, "the network guard left no log"],
  ["a log that never armed", "socket.connect to '203.0.113.7'\n", "the network guard didn't arm"],
] as const;
for (const [name, log, message] of throwing) {
  test(`netFindings: throws on ${name}`, () => {
    const workdir = workdirWith(log);
    try {
      let thrown: unknown = null;
      try {
        netFindings(running(workdir));
      } catch (e) {
        thrown = e;
      }
      expect(thrown).toBeInstanceOf(Error);
      expect((thrown as Error).message).toBe(message); // the whole message, not a part of it
    } finally {
      rmSync(workdir, { recursive: true, force: true });
    }
  });
}
