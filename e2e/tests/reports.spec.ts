// M7's reports (PLAN §8): a tax year with a synthetic purchase and sale in a custodial account shows
// its Form 8949 row, its audit-trail entries and, on every report, the envelope: the app version,
// rule set, time zone, input hash and the unsupported list (T-503, T-507). A year whose sale has no
// lots is blocked, and still shows the envelope and ADR 0040's position (T-507, PLAN M7). A choice of
// lots that went stale is warned about on every report, before its figures, and in the audit trail
// (ADR 0044, T-508). The production build under the real CSP. Synthetic data only.
import { pathToFileURL } from "node:url";

import { expect, type Page, test } from "@playwright/test";

import { openTab, startApp, stop, watchCsp } from "./app";

const REPORTS = ["report-8949", "report-income", "report-summary", "report-holdings", "report-audit-trail"];

/** A POST through the API with the page's own session (same origin, under the CSP): the UI has no form
 * for custodial accounts yet (#319). Throws on a refusal, so a setup step can't fail silently. */
async function post(page: Page, path: string, body: object): Promise<number> {
  return page.evaluate(
    async ([p, b]) => {
      const response = await fetch(p, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify(b),
      });
      if (!response.ok) throw new Error(`POST ${p} was refused: ${response.status}`);
      return ((await response.json()) as { id: number }).id;
    },
    [path, body] as const,
  );
}

async function open(page: Page, launchFile: string, year: string) {
  await page.goto(pathToFileURL(launchFile).href);
  await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");
  return async () => {
    await openTab(page, "Reports");
    await page.locator("#report-year").selectOption(year);
    await page.locator("#reports-refresh").click();
  };
}

test("the reports view shows a year's sale, its audit trail and every report's envelope", async ({ page }) => {
  const violations = await watchCsp(page);
  const app = await startApp();
  try {
    const load = await open(page, app.launchFile, "2025");
    const exchange = await post(page, "/api/entities", { name: "An exchange", kind: "exchange" });
    const account = await post(page, "/api/tax-accounts", { name: "Broker", kind: "custodial", entity_id: exchange });
    await post(page, "/api/events", { kind: "buy", account, at: "2025-01-02T10:00:00Z", sats: 100_000, usd: "50.00" });
    const sale = await post(page, "/api/events", {
      kind: "sell",
      account,
      at: "2025-03-01T10:00:00Z",
      sats: 40_000,
      usd: "30.00",
    });
    await load();

    await openTab(page, "Reports");
    const row = page.locator("#report-8949 .form8949-box tbody tr");
    await expect(row).toHaveCount(1);
    await expect(row).toContainText("0.00040000 BTC");
    await expect(row).toContainText("30.00");
    await expect(row).toContainText("10.00");
    await expect(page.locator("#report-8949 .report-blocked")).toHaveCount(0);

    const trail = page.locator("#report-audit-trail .audit-entry");
    await expect(trail).toHaveCount(2);
    await expect(page.locator(`#report-audit-trail .audit-entry[data-event="${sale}"]`)).toContainText("FIFO");
    await expect(page.locator("#report-audit-trail .audit-not-recorded li").first()).toBeVisible();
    await expect(page.locator("#report-audit-trail .audit-pool")).toHaveCount(0); // no lot left on no coin

    // Every report carries the envelope, blocked or not (T-507), and ADR 0040's position (PLAN M7).
    for (const id of REPORTS) {
      const report = page.locator(`#${id}`);
      await expect(report.locator(".envelope-app-version")).not.toBeEmpty();
      await expect(report.locator(".envelope-ruleset")).not.toBeEmpty();
      await expect(report.locator(".envelope-time-zone")).toHaveText("UTC");
      await expect(report.locator(".envelope-confirmations")).toHaveText("6");
      await expect(report.locator(".envelope-input-hash")).toHaveText(/^[0-9a-f]{64}$/);
      await expect(report.locator(".envelope-unsupported li").filter({ hasText: "state taxes" })).toHaveCount(1);
      await openTab(page, "Reports");
      await expect(report.locator(".report-position-late")).toContainText("ADR 0040");
      await expect(report.locator(".report-suggested")).toHaveCount(0); // nothing suggests one applies (T-507)
    }
    // nothing changed while they loaded, so the five input hashes agree
    await expect(page.locator("#reports-mixed")).toHaveCount(0);

    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});

test("a year whose sale has no lots is blocked, and still shows its envelope and ADR 0040's position", async ({
  page,
}) => {
  const violations = await watchCsp(page);
  const app = await startApp();
  try {
    const load = await open(page, app.launchFile, "2024");
    const exchange = await post(page, "/api/entities", { name: "An exchange", kind: "exchange" });
    const account = await post(page, "/api/tax-accounts", { name: "Broker", kind: "custodial", entity_id: exchange });
    // a sale with no purchase before it: no lots to come from
    const sale = await post(page, "/api/events", {
      kind: "sell",
      account,
      at: "2024-03-01T10:00:00Z",
      sats: 40_000,
      usd: "30.00",
    });
    // bitcoin bought before 2017's forks, in another account (the sale stays without lots)
    const old = await post(page, "/api/tax-accounts", { name: "Old broker", kind: "custodial", entity_id: exchange });
    await post(page, "/api/events", { kind: "buy", account: old, at: "2016-05-01T10:00:00Z", sats: 1_000, usd: "5.00" });
    await load();

    await openTab(page, "Reports");
    const report = page.locator("#report-8949");
    await expect(report.locator("h3")).toHaveText("Form 8949, 2024");
    await expect(report.locator(".report-blocked")).toContainText(`Event ${sale}:`);
    await expect(report.locator(".report-blocked")).toContainText("has no lots to come from");
    await expect(report.locator(".form8949-box")).toHaveCount(0);
    await expect(report.locator(".envelope-input-hash")).toHaveText(/^[0-9a-f]{64}$/);
    await expect(report.locator(".envelope-unsupported li").filter({ hasText: "state taxes" })).toHaveCount(1);
    // the data suggests forked coins may apply, and a blocked report says so too (T-507)
    await expect(report.locator(".report-suggested li")).toHaveText([
      "Some of your bitcoin was acquired on or before 2018-03-01. If you still held it during the forks of " +
        "2017 and early 2018 (Bitcoin Cash on 2017-08-01, Bitcoin Gold on 2017-10-24, and others), you may have " +
        "received forked or airdropped coins, Bitcoin SV among them through Bitcoin Cash. They aren't " +
        "supported: any income from receiving them, and their sales, aren't in these reports.",
    ]);
    await expect(report.locator(".report-position-late")).toContainText(
      "ADR 0040: a late lot choice is judged against a full replay",
    );
    // a blocked run has no figures, so no late warnings or stopped replay
    await expect(report.locator(".report-late, .report-replay-stopped")).toHaveCount(0);

    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});

test("a stale choice of lots is warned about on every report, before its figures, and in the audit trail", async ({
  page,
}) => {
  const violations = await watchCsp(page);
  const app = await startApp();
  try {
    const load = await open(page, app.launchFile, "2025");
    // As in the API's tests: on an exchange account in manual mode (a wallet's coins choose its lots,
    // ADR 0041), an earlier sale with no choice sold the first purchase's lot by FIFO, so the later
    // sale's choice of that lot is stale and FIFO is taken (ADR 0044).
    const exchange = await post(page, "/api/entities", { name: "An exchange", kind: "exchange" });
    const manual = await post(page, "/api/tax-accounts", {
      name: "Hand-picked",
      kind: "custodial",
      entity_id: exchange,
      automatic: false,
    });
    const first = await post(page, "/api/events", {
      kind: "buy",
      account: manual,
      at: "2024-01-02T12:00:00Z",
      sats: 1_000,
      usd: "10.00",
    });
    await post(page, "/api/events", { kind: "buy", account: manual, at: "2024-02-02T12:00:00Z", sats: 1_000, usd: "20.00" });
    await post(page, "/api/events", { kind: "sell", account: manual, at: "2024-03-02T12:00:00Z", sats: 1_000, usd: "15.00" });
    const sale = await post(page, "/api/events", {
      kind: "sell",
      account: manual,
      at: "2025-03-01T12:00:00Z",
      sats: 500,
      usd: "30.00",
    });
    await post(page, "/api/events/identify", { id: sale, choices: [{ lot: `${first}`, sats: 500 }] });
    await load();

    for (const id of REPORTS) {
      const report = page.locator(`#${id}`);
      await openTab(page, "Reports");
      await expect(report.locator(".report-blocked")).toHaveCount(0);
      const stale = report.locator(".report-stale");
      await expect(stale).toContainText(`Event ${sale}:`);
      await expect(stale).toContainText("FIFO");
    }
    // the warning comes before the report's figures (its table, or the audit trail's list)
    const before = await page.evaluate(
      (ids) =>
        ids.map((id) => {
          const section = document.getElementById(id);
          await openTab(page, "Reports");
          const warning = section?.querySelector(".report-stale");
          const figures = section?.querySelector("table, ol.audit-trail");
          if (!warning || !figures) return null;
          return (warning.compareDocumentPosition(figures) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
        }),
      REPORTS,
    );
    expect(before).toEqual(REPORTS.map(() => true));

    const entry = page.locator(`#report-audit-trail .audit-entry[data-event="${sale}"]`);
    await expect(entry.locator(".audit-stale")).toContainText("FIFO was used");
    await expect(entry.locator(".audit-stale")).toContainText(`${first}`);

    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
