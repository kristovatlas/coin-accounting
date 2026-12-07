// M7's exports (PLAN §8, ADR 0045, architecture §6): a tax year's Form 8949 is saved to the data
// directory's exports folder, on the volume, and then downloaded, only after the warning that the browser
// saves it outside the volume (T-108). The file is type-aware CSV with the envelope after its rows
// (T-702, T-503). A blocked report has no export buttons. The production build under the real CSP.
// Synthetic data only.
import { readFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";

import { expect, type Page, test } from "@playwright/test";

import { openTab, startApp, stop, watchCsp } from "./app";

/** A POST through the API with the page's own session (the UI has no form for custodial accounts, #319). */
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

test("a year's Form 8949 is saved to the exports folder, then downloaded after the destination warning", async ({
  page,
}) => {
  const violations = await watchCsp(page);
  const app = await startApp();
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");
    const exchange = await post(page, "/api/entities", { name: "An exchange", kind: "exchange" });
    const account = await post(page, "/api/tax-accounts", { name: "Broker", kind: "custodial", entity_id: exchange });
    await post(page, "/api/events", { kind: "buy", account, at: "2025-01-02T10:00:00Z", sats: 100_000, usd: "50.00" });
    const sale = await post(page, "/api/events", {
      kind: "sell",
      account,
      at: "2025-03-01T10:00:00Z",
      sats: 40_000,
      usd: "10.00",
    });
    await openTab(page, "Reports");
    await page.locator("#report-year").selectOption("2025");
    await page.locator("#reports-refresh").click();
    const report = page.locator("#report-8949");
    await expect(report.locator(".form8949-box tbody tr")).toHaveCount(1);
    const hash = await report.locator(".envelope-input-hash").innerText();

    // Saved on the volume: the app names the file.
    await report.locator(".export-save").click();
    await expect(report.locator(".export-note")).toHaveText(
      /^Saved as form-8949-2025-\d{8}t\d{6}z\.csv in the exports folder of the data directory\.$/,
    );

    // A download warns first, and Cancel downloads nothing.
    await report.locator(".export-download").click();
    await expect(report.locator(".export-confirm")).toContainText("outside the encrypted data volume");
    await report.locator(".export-cancel").click();
    await expect(report.locator(".export-confirm")).toHaveCount(0);

    await report.locator(".export-download").click();
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      report.locator(".export-confirm-download").click(),
    ]);
    expect(download.suggestedFilename()).toMatch(/^form-8949-2025-\d{8}t\d{6}z\.csv$/);
    const text = await readFile(await download.path(), "utf-8");
    const [rows, totals, late, envelope] = text.split("\r\n\r\n");
    expect(late.startsWith('"late_event","identified_at"')).toBe(true); // no late choice: its header alone
    expect(rows.split("\r\n")[1]).toContain(`"H","0.00040000 BTC","2025-01-02",2025-03-01,10.00,20.00,-10.00,"short","${sale}"`);
    expect(totals).toContain('"H",1,10.00,20.00,-10.00');
    expect(envelope).toContain(`"input_hash","${hash}"`);
    expect(envelope).toContain('"tax_year","2025"');
    await expect(report.locator(".export-note")).toHaveText(/^Downloaded as form-8949-2025-\d{8}t\d{6}z\.csv\.$/);

    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});

test("a blocked report offers no export", async ({ page }) => {
  const violations = await watchCsp(page);
  const app = await startApp();
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");
    const exchange = await post(page, "/api/entities", { name: "An exchange", kind: "exchange" });
    const account = await post(page, "/api/tax-accounts", { name: "Broker", kind: "custodial", entity_id: exchange });
    // a sale with no purchase before it: no lots to come from
    await post(page, "/api/events", { kind: "sell", account, at: "2024-03-01T10:00:00Z", sats: 40_000, usd: "30.00" });
    await openTab(page, "Reports");
    await page.locator("#report-year").selectOption("2024");
    await page.locator("#reports-refresh").click();
    await expect(page.locator("#report-8949 .report-blocked")).toBeVisible();
    await expect(page.locator("#report-8949 .report-export")).toHaveCount(0);
    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
