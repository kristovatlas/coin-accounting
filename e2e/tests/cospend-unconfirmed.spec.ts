// The graph's co-spend panel withholds its suggestion for a transaction that isn't confirmed (THREAT_MODEL
// T-504, T-506; #611): it may be replaced or never confirm, so nothing about its inputs is suggested. The
// harness funds a coin of the user's wallet and a coin nobody records, confirmed, then sends a
// transaction spending both to the node's mempool and never mines it (e2e/harness/unconfirmed.py).
// Confirmed, the panel would suggest the unrecorded coin's address as the user's (cospend.spec.ts);
// unconfirmed, it says why it suggests nothing. The production build under the real CSP. Synthetic
// regtest data only.
import { pathToFileURL } from "node:url";

import { expect, test } from "@playwright/test";

import { openTab, startApp, stop, watchCsp } from "./app";

test("the graph withholds the co-spend suggestion for an unconfirmed transaction, and says why", async ({
  page,
}) => {
  test.setTimeout(240_000);
  const violations = await watchCsp(page);
  const app = await startApp({ withUnconfirmed: true });
  try {
    const chain = app.unconfirmed;
    if (!chain) throw new Error("the harness made no unconfirmed co-spend");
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

    // The co-spend, opened from the mempool: unconfirmed, with the wallet's coin and the unrecorded one
    // among its inputs. Nothing is suggested, and the panel says why.
    await openTab(page, "Graph");
    await page.locator("#graph-txid").fill(chain.cospend_txid);
    await page.locator("#graph-open").click();
    await expect(page.locator("#graph-panel-txid")).toHaveText(chain.cospend_txid);
    await expect(page.locator("#graph-panel-txid + p")).toHaveText("Unconfirmed");
    const node = (id: string) => page.locator(`#graph-nodes [data-node="${id}"]`);
    await expect(node(`out:${chain.funding_txid}:0`)).toHaveCount(1);
    await expect(node(`out:${chain.funding_txid}:1`)).toHaveCount(1);
    await expect(page.locator("#graph-cospend-withheld")).toHaveText(
      "This transaction isn't confirmed yet (it may be replaced), so its inputs aren't suggested.",
    );
    // Withheld, not empty: the panel doesn't say there is nothing to suggest, and offers no address.
    await expect(page.locator("#graph-cospend-none")).toHaveCount(0);
    await expect(page.locator("#graph-cospend-list .graph-cospend-item")).toHaveCount(0);
    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
