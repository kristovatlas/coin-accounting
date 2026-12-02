// The sell planner's notices for transactions it can't see whole and for receipts it can't apply (PLAN §5,
// M4; THREAT_MODEL T-511; #611). On the harness's payment chain (e2e/harness/payment.py), before any
// transaction is opened in the graph, the plan lists the wallet's three transactions as not held whole in
// the cache, so links through them may be missing; opening two of them in the graph removes those two from
// the list. An override stored for a coin that isn't the wallet's is listed as one the plan couldn't
// apply, with that reason, and links nothing. The production build under the real CSP. Synthetic regtest
// data only.
import { pathToFileURL } from "node:url";

import { expect, type Page, test } from "@playwright/test";

import { startApp, stop, watchCsp } from "./app";

/** A POST through the API with the page's own session: the new row's id. Throws on a refusal. */
async function post(page: Page, path: string, body: object): Promise<number> {
  const [status, id] = await page.evaluate(
    async ([p, b]) => {
      const response = await fetch(p, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify(b),
      });
      return [response.status, ((await response.json()) as { id?: number }).id] as const;
    },
    [path, body] as const,
  );
  if (status !== 201 || typeof id !== "number") throw new Error(`POST ${path} was refused (${status})`);
  return id;
}

test("the sell planner lists transactions not held whole, and an override it can't apply, with the reason", async ({
  page,
}) => {
  test.setTimeout(240_000);
  const violations = await watchCsp(page);
  const app = await startApp({ withPayment: true });
  try {
    const chain = app.payment;
    if (!chain) throw new Error("the harness made no payment");
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");

    // The user's wallet holds the payer's, the change's and the received coin's addresses, scanned.
    await page.locator("#new-wallet-name").fill("Hot wallet");
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Hot wallet"]);
    await page.locator("#kind-addresses").check();
    const mine = [chain.payer_address, chain.change_address, chain.received_address];
    await page.locator("#import-text").fill(mine.join("\n"));
    await page.locator("#preview-button").click();
    await page.locator("#import-button").click();
    await expect(page.locator("#import-result")).toContainText("Imported 3 new addresses.");
    const holding = (address: string) => page.locator("#holdings-addresses tbody tr", { hasText: address });
    await expect(async () => {
      await page.locator("#holdings-refresh").click();
      for (const address of mine) {
        await expect(holding(address).locator(".scan")).toHaveText("scanned", { timeout: 2_000 });
      }
    }).toPass({ timeout: 60_000 });

    // Nothing opened in the graph yet: the plan covers every address through the tip, but holds none of
    // the wallet's transactions whole, and says links through them may be missing.
    const uncached = page.locator("#planner-uncached");
    const listed = async () => (await uncached.locator("li.txid").allTextContents()).sort();
    await expect(async () => {
      await page.locator("#planner-refresh").click();
      await expect(page.locator("#planner-as-of")).toHaveText("As of block 110.", { timeout: 2_000 });
      await expect(page.locator("#planner-incomplete")).toHaveCount(0, { timeout: 2_000 });
      await expect(uncached).toHaveCount(1, { timeout: 2_000 });
    }).toPass({ timeout: 60_000 });
    await expect(uncached).toContainText("aren't held whole in the cache");
    await expect(uncached).toContainText("links through them may be missing");
    expect(await listed()).toEqual([chain.funding_txid, chain.payment_txid, chain.receipt_txid].sort());

    // Opening the payment and the receipt in the graph holds them whole: only the funding is left listed.
    for (const txid of [chain.payment_txid, chain.receipt_txid]) {
      await page.locator("#graph-txid").fill(txid);
      await page.locator("#graph-open").click();
      await expect(page.locator("#graph-panel-txid")).toHaveText(txid);
    }
    await page.locator("#planner-refresh").click();
    await expect.poll(listed).toEqual([chain.funding_txid]);
    await expect(page.locator("#planner-partial")).toHaveCount(0); // Core sent each input's spent coin

    // An override the user stored for a coin that isn't the wallet's: the funding's output that paid the
    // exchange's address, which the receipt then spent. The API stores it (it names any coin, and the plan
    // decides what it applies to), so the plan lists it as one it couldn't apply, with the reason.
    const exchange = await post(page, "/api/entities", { name: "An exchange", kind: "exchange" });
    const theirs = { txid: chain.funding_txid, vout: 1 }; // harness.payment: the funding's output 1
    const status = await page.evaluate(async (body) => {
      const response = await fetch("/api/tags/doxx-override", {
        method: "POST",
        headers: {
          Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify(body),
      });
      return response.status;
    }, { ...theirs, entity_id: exchange, present: true });
    expect(status).toBe(200);

    const unresolved = page.locator("#planner-unresolved");
    await expect(async () => {
      await page.locator("#planner-refresh").click();
      await expect(unresolved).toHaveCount(1, { timeout: 2_000 });
    }).toPass({ timeout: 30_000 });
    await expect(unresolved).toContainText("Some recorded receipts or overrides couldn't be applied:");
    const item = unresolved.locator("li");
    await expect(item).toHaveCount(1);
    await expect(item).toHaveText(
      `Your override for ${theirs.txid}:${theirs.vout} and An exchange: the coin isn't one of yours`,
    );
    // It links nothing: none of the wallet's coins is listed as the exchange's.
    await expect(page.locator("#sell-planner .planner-utxos .planner-link")).toHaveCount(0);
    await expect(page.locator("#sell-planner")).not.toContainText(/private|clean/i); // T-505
    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
