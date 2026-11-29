// M7's reports (PLAN §8): a tax year with a synthetic purchase and sale in a custodial account shows
// its Form 8949 row, its audit-trail entries and, on every report, the envelope: the app version,
// rule set, time zone, input hash and the unsupported list (T-503, T-507). The production build under
// the real CSP. Synthetic data only.
import { pathToFileURL } from "node:url";

import { expect, test } from "@playwright/test";

import { startApp, stop, watchCsp } from "./app";

test("the reports view shows a year's sale, its audit trail and every report's envelope", async ({ page }) => {
  const violations = await watchCsp(page);
  const app = await startApp();
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");

    // The UI has no form for custodial accounts yet (#319): make one, and its events, through the API
    // with the page's own session (same origin, under the CSP).
    const ids = await page.evaluate(async () => {
      const post = async (path: string, body: object) => {
        const response = await fetch(path, {
          method: "POST",
          headers: {
            Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}`,
            "Content-Type": "application/json",
          },
          body: JSON.stringify(body),
        });
        return ((await response.json()) as { id: number }).id;
      };
      const exchange = await post("/api/entities", { name: "An exchange", kind: "exchange" });
      const account = await post("/api/tax-accounts", { name: "Broker", kind: "custodial", entity_id: exchange });
      const buy = await post("/api/events", {
        kind: "buy",
        account,
        at: "2025-01-02T10:00:00Z",
        sats: 100_000,
        usd: "50.00",
      });
      const sale = await post("/api/events", {
        kind: "sell",
        account,
        at: "2025-03-01T10:00:00Z",
        sats: 40_000,
        usd: "30.00",
      });
      return { buy, sale };
    });

    await page.locator("#report-year").selectOption("2025");
    await page.locator("#reports-refresh").click();

    const row = page.locator("#report-8949 .form8949-box tbody tr");
    await expect(row).toHaveCount(1);
    await expect(row).toContainText("0.00040000 BTC");
    await expect(row).toContainText("30.00");
    await expect(row).toContainText("10.00");
    await expect(page.locator("#report-8949 .report-blocked")).toHaveCount(0);

    const trail = page.locator("#report-audit-trail .audit-entry");
    await expect(trail).toHaveCount(2);
    await expect(page.locator(`#report-audit-trail .audit-entry[data-event="${ids.sale}"]`)).toContainText("FIFO");
    await expect(page.locator("#report-audit-trail .audit-not-recorded li").first()).toBeVisible();

    // Every report carries the envelope, blocked or not (T-507).
    for (const id of ["report-8949", "report-income", "report-summary", "report-holdings", "report-audit-trail"]) {
      const report = page.locator(`#${id}`);
      await expect(report.locator(".envelope-app-version")).not.toBeEmpty();
      await expect(report.locator(".envelope-ruleset")).not.toBeEmpty();
      await expect(report.locator(".envelope-time-zone")).toHaveText("UTC");
      await expect(report.locator(".envelope-input-hash")).toHaveText(/^[0-9a-f]{64}$/);
      await expect(report.locator(".envelope-unsupported li").filter({ hasText: "state taxes" })).toHaveCount(1);
    }

    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
