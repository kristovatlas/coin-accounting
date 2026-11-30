// M6's coin tracing screens (ADR 0041, ADR 0046 §6, #293): set and clear a wallet's tracking start,
// open an event's links and see malformed links refused before anything is sent, and see a block-time
// override refused for a malformed txid (in the page) and for a transaction the chain cache doesn't
// hold (by the app, with its own message). The production build under the real CSP. Synthetic data only.
import { pathToFileURL } from "node:url";

import { expect, type Page, test } from "@playwright/test";

import { startApp, stop, watchCsp } from "./app";

/** A POST through the API with the page's own session (same origin, under the CSP). Throws on a refusal,
 * so a setup step can't fail silently. */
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

test("a wallet's tracking start is set and cleared, an event's links open, and bad input is refused", async ({
  page,
}) => {
  const violations = await watchCsp(page);
  const app = await startApp();
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");
    await expect(page.locator("#tracing")).toContainText("No self-custody wallet yet.");

    await page.locator("#new-wallet-name").fill("Cold wallet");
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Cold wallet"]);
    await page.locator("#tracing-refresh").click();

    // The tracking start: none, set, then cleared.
    const row = page.locator("#tracking-starts tbody tr");
    await expect(row).toHaveCount(1);
    await expect(row.locator("td").nth(1)).toHaveText("none");
    await expect(row.locator(".clear-start")).toHaveCount(0);
    await row.getByLabel("Tracking start for Cold wallet (UTC)").fill("2025-01-01T00:00:00");
    await row.locator(".set-start").click();
    await expect(row.locator("td").nth(1)).toHaveText(/^2025-01-01T00:00:00(\+00:00|Z)$/);
    await row.locator(".clear-start").click();
    await expect(row.locator("td").nth(1)).toHaveText("none");

    // An event's links: none yet; a malformed link is refused in the page.
    const account = await page.evaluate(async () => {
      const response = await fetch("/api/accounts", {
        headers: { Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}` },
      });
      return ((await response.json()) as { tax_accounts: { id: number }[] }).tax_accounts[0]?.id;
    });
    const buy = await post(page, "/api/events", {
      kind: "buy",
      account,
      at: "2025-01-02T10:00:00Z",
      sats: 100_000,
      usd: "50.00",
    });
    await page.locator("#links-event").fill("zero");
    await page.locator("#links-show").click();
    await expect(page.locator("#tracing-error")).toHaveText("Enter the event's number, as the Events list shows it.");
    await page.locator("#links-event").fill(String(buy));
    await page.locator("#links-show").click();
    await expect(page.locator("#links-panel")).toContainText(`Event ${buy}`);
    await expect(page.locator("#links-panel")).toContainText("No links.");
    await expect(page.locator("#tracing-error")).toHaveCount(0);
    await page.locator("#link-txid").fill("ab".repeat(31));
    await page.locator("#link-add-button").click();
    await expect(page.locator("#tracing-error")).toHaveText("A transaction id is 64 lowercase hex characters.");
    await page.locator("#link-txid").fill("ab".repeat(32));
    await page.locator("#link-add-button").click();
    await expect(page.locator("#tracing-error")).toHaveText("Enter the output's number (0 or more).");
    await page.locator("#link-vout").fill("0");
    await page.locator("#link-btc").fill("1,5");
    await page.locator("#link-add-button").click();
    await expect(page.locator("#tracing-error")).toHaveText("Enter the amount the link covers, in BTC.");

    // A block-time override: a malformed txid is refused in the page, an uncached one by the app.
    await expect(page.locator("#tracing")).toContainText("No overrides.");
    await page.locator("#override-txid").fill("XYZ");
    await page.locator("#override-set").click();
    await expect(page.locator("#tracing-error")).toHaveText("A transaction id is 64 lowercase hex characters.");
    await page.locator("#override-txid").fill("cd".repeat(32));
    await page.locator("#override-set").click();
    await expect(page.locator("#tracing-error")).toHaveText("Enter the time to use for the transaction, in UTC.");
    await page.locator("#override-at").fill("2025-01-02T10:00:00");
    await page.locator("#override-set").click();
    await expect(page.locator("#tracing-error")).toContainText("sync first");
    await expect(page.locator("#block-times")).toHaveCount(0);

    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
