// Co-spend suggestions in the graph (PLAN §3, M4; THREAT_MODEL T-504; #411): a transaction spends a coin
// of the user's wallet together with a coin of an address tagged as an exchange's and one of an address
// the app doesn't hold. The graph suggests that last address as either owner's, warns of a shared spend,
// preselects neither, withholds the suggestion while the transaction is flagged as mixing, remembers a
// rejection (and undoes it), and records the address once the user accepts an owner. Opening the
// transaction reads it once (#411). The production build under the real CSP. Synthetic regtest data
// only: the harness makes the coins and the co-spend (e2e/harness/cospend.py).
import { pathToFileURL } from "node:url";

import { expect, type Page, test } from "@playwright/test";

import { openTab, startApp, stop, watchCsp } from "./app";

/** A POST through the API with the page's own session. Throws on a refusal. */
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

test("a co-spend suggestion is shown, withheld while flagged, rejected, undone and accepted", async ({ page }) => {
  test.setTimeout(240_000);
  const violations = await watchCsp(page);
  const app = await startApp({ withCoSpend: true });
  try {
    const chain = app.cospend;
    if (!chain) throw new Error("the harness made no co-spend");
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");

    // The user's wallet holds the first coin's address, scanned.
    await openTab(page, "Import");
    await page.locator("#new-wallet-name").fill("Hot wallet");
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Hot wallet"]);
    await page.locator("#kind-addresses").check();
    await page.locator("#import-text").fill(chain.owned_address);
    await page.locator("#preview-button").click();
    await page.locator("#import-button").click();
    await expect(page.locator("#import-result")).toContainText("Imported 1 new address.");
    await openTab(page, "Holdings");
    const holding = (address: string) => page.locator("#holdings-addresses tbody tr", { hasText: address });
    await expect(async () => {
      await openTab(page, "Holdings");
      await page.locator("#holdings-refresh").click();
      await expect(holding(chain.owned_address).locator(".scan")).toHaveText("scanned", { timeout: 2_000 });
    }).toPass({ timeout: 60_000 });
    await post(page, "/api/entities", { name: "An exchange", kind: "exchange" });

    // Opening the co-spend reads it once: its panel shows the answer the opening got (#411).
    let reads = 0;
    page.on("request", (request) => {
      if (new URL(request.url()).pathname === "/api/graph/tx") reads += 1;
    });
    const node = (id: string) => page.locator(`#graph-nodes [data-node="${id}"]`);
    await openTab(page, "Graph");
    const suggestions = page.locator("#graph-cospend-list .graph-cospend-item");
    await page.locator("#graph-txid").fill(chain.cospend_txid);
    await page.locator("#graph-open").click();
    await expect(page.locator("#graph-panel-txid")).toHaveText(chain.cospend_txid);
    // Only the wallet's input is recorded: both other addresses are suggested as the user's.
    await expect(suggestions).toHaveCount(2);
    for (const address of [chain.tagged_address, chain.unknown_address]) {
      await openTab(page, "Graph");
      const item = suggestions.filter({ hasText: address });
      await expect(item.locator("span.graph-cospend-owner")).toHaveText("Perhaps You, in Hot wallet");
    }
    await expect(page.locator("#graph-cospend-shared")).toHaveCount(0);
    expect(reads).toBe(1);

    // Tag the second input's address as the exchange's, then select the co-spend again: it is read again.
    await node(`out:${chain.funding_txid}:1`).click();
    await page.locator("#tag-owner").selectOption({ label: "An exchange" });
    await page.locator("#tag-save").click();
    await expect(page.locator("#tag-result")).toHaveText("Tagged. The app is scanning this address's history.");
    await node(`tx:${chain.cospend_txid}`).click();
    await expect(page.locator("#graph-panel-txid")).toHaveText(chain.cospend_txid);
    await expect(suggestions).toHaveCount(1);
    expect(reads).toBe(2);

    // Two owners' inputs: a likely shared spend, and no owner is preselected.
    const item = suggestions.filter({ hasText: chain.unknown_address });
    const owner = page.getByLabel(`Owner of ${chain.unknown_address}`);
    await expect(page.locator("#graph-cospend-shared")).toBeVisible();
    await expect(owner.locator("option")).toHaveText(["Choose an owner…", "You, in Hot wallet", "An exchange"]);
    await expect(owner).toHaveValue("");
    await expect(item.locator(".graph-cospend-accept")).toBeDisabled();
    await expect(item.locator(".graph-cospend-reject")).toBeDisabled();

    // Flagged as mixing, the transaction suggests nothing; unflagged, it suggests again.
    await page.locator("#graph-mixing").check();
    await page.locator("#graph-mixing-save").click();
    await expect(page.locator("#graph-mixing-result")).toHaveText("Marked as a mixing transaction.");
    await expect(page.locator("#graph-cospend-withheld")).toHaveText(
      "You marked this as a mixing transaction, so its other inputs aren't suggested.",
    );
    await expect(suggestions).toHaveCount(0);
    await page.locator("#graph-mixing").uncheck();
    await page.locator("#graph-mixing-save").click();
    await expect(page.locator("#graph-mixing-result")).toHaveText("Marked as not a mixing transaction.");
    await expect(page.locator("#graph-cospend-withheld")).toHaveCount(0);
    await expect(suggestions).toHaveCount(1);

    // Rejected as the exchange's, it is left with the user as its one choice; the rejection is undone.
    await owner.selectOption({ label: "An exchange" });
    await item.locator(".graph-cospend-reject").click();
    await expect(page.locator("#graph-cospend-result")).toHaveText(
      `Remembered that ${chain.unknown_address} isn't An exchange's. It won't be suggested as theirs again, here or in any other transaction.`,
    );
    await expect(item.locator(".graph-cospend-rejected")).toContainText("Not An exchange's (you rejected it)");
    await expect(item.locator("span.graph-cospend-owner")).toHaveText("Perhaps You, in Hot wallet");
    await item.locator(".graph-cospend-undo").click();
    await expect(page.locator("#graph-cospend-result")).toHaveText(`Undid the rejection for ${chain.unknown_address}.`);
    // read again: no pick carries over, so the owner just rejected isn't preselected (#413)
    await expect(item.locator(".graph-cospend-rejected")).toHaveCount(0);
    await expect(owner).toHaveValue("");
    await expect(item.locator(".graph-cospend-accept")).toBeDisabled();
    await expect(item.locator(".graph-cospend-reject")).toBeDisabled();

    // Accepted as the user's, in the wallet, with a label: recorded, scanned, and no longer suggested.
    await owner.selectOption({ label: "You, in Hot wallet" });
    await page.getByLabel(`Label for ${chain.unknown_address}`).fill("Change");
    await item.locator(".graph-cospend-accept").click();
    await expect(page.locator("#graph-cospend-result")).toHaveText(
      `Recorded ${chain.unknown_address} as yours, in Hot wallet. The app is scanning this address's history.`,
    );
    await expect(page.locator("#graph-cospend-none")).toBeVisible();
    await expect(suggestions).toHaveCount(0);
    await node(`out:${chain.funding_txid}:2`).click();
    await expect(page.locator("#graph-panel-owner")).toHaveText("Owner: You (Change)");
    await expect(async () => {
      await openTab(page, "Holdings");
      await page.locator("#holdings-refresh").click();
      await expect(holding(chain.unknown_address).locator(".scan")).toHaveText("scanned", { timeout: 2_000 });
    }).toPass({ timeout: 60_000 });

    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
