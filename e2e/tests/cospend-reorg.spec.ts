// The graph's co-spend panel withholds its suggestion for a transaction a reorg removed while the app
// ran, even once it is confirmed again (THREAT_MODEL T-504, T-207, T-506; #611): what was built on it waits
// for review first. The harness confirms a transaction spending a coin of the user's wallet together
// with a coin nobody records (e2e/harness/reorg.py); the panel suggests the unrecorded coin's address as
// the user's. Then the spec asks the harness for a reorg: the transaction's block is replaced by a longer
// chain that confirms it again. Once the app's tip poller has seen the reorg, the panel suggests nothing
// and says why. The production build under the real CSP. Synthetic regtest data only.
import { pathToFileURL } from "node:url";

import { expect, test } from "@playwright/test";

import { openTab, startApp, stop, watchCsp } from "./app";

test("the graph withholds the co-spend suggestion for a transaction a reorg removed, and says why", async ({
  page,
}) => {
  test.setTimeout(300_000);
  const violations = await watchCsp(page);
  const app = await startApp({ withReorg: true });
  try {
    const chain = app.reorg;
    if (!chain || !app.requestReorg) throw new Error("the harness made no reorg chain");
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");

    // The user's wallet holds the first coin's address, scanned.
    await openTab(page, "Import");
    await page.locator("#new-wallet-name").fill("Hot wallet");
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Hot wallet"]);
    await page.locator("#kind-addresses").check();
    await page.locator("#import-text").fill(chain.wallet_address);
    await page.locator("#preview-button").click();
    await page.locator("#import-button").click();
    await expect(page.locator("#import-result")).toContainText("Imported 1 new address.");
    await openTab(page, "Holdings");
    const holding = (address: string) => page.locator("#holdings-addresses tbody tr", { hasText: address });
    await expect(async () => {
      await openTab(page, "Holdings");
      await page.locator("#holdings-refresh").click();
      await expect(holding(chain.wallet_address).locator(".scan")).toHaveText("scanned", { timeout: 2_000 });
    }).toPass({ timeout: 60_000 });

    // Before the reorg: the confirmed co-spend (opened, so the app caches it) suggests the unrecorded
    // coin's address as the user's.
    await openTab(page, "Graph");
    const suggestions = page.locator("#graph-cospend-list .graph-cospend-item");
    const withheld = page.locator("#graph-cospend-withheld");
    const open = async () => {
      await openTab(page, "Graph");
      await page.locator("#graph-txid").fill(chain.cospend_txid);
      await page.locator("#graph-open").click();
      await expect(page.locator("#graph-panel-txid")).toHaveText(chain.cospend_txid);
    };
    await open();
    await expect(page.locator("#graph-panel-txid + p")).toHaveText("Confirmed");
    await expect(suggestions).toHaveCount(1);
    await expect(suggestions.filter({ hasText: chain.unknown_address })).toHaveCount(1);
    await expect(withheld).toHaveCount(0);

    // The reorg: the co-spend's block is replaced, and a longer chain confirms it again.
    const reorged = await app.requestReorg();
    expect(chain.tip_height).toBe(109);
    expect(reorged.tip_height).toBe(110);

    // Once the app has seen it (its tip poller runs every 30 seconds), the co-spend, confirmed again,
    // suggests nothing: a reorg removed it once, and what was built on it waits for review.
    await expect(async () => {
      await open();
      await openTab(page, "Graph");
      await expect(withheld).toHaveCount(1, { timeout: 2_000 });
    }).toPass({ timeout: 120_000 });
    await expect(withheld).toHaveText(
      "A reorg removed this transaction once, and what was built on it waits for review, so its inputs" +
        " aren't suggested.",
    );
    await expect(page.locator("#graph-panel-txid + p")).toHaveText("Confirmed");
    await expect(suggestions).toHaveCount(0);
    await expect(page.locator("#graph-cospend-none")).toHaveCount(0); // withheld, not nothing to suggest
    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
