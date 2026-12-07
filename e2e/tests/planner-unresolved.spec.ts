// The sell planner's notices for transactions it can't see whole and for overrides it can't apply (PLAN §5,
// M4; THREAT_MODEL T-511; #611). On the harness's payment chain (e2e/harness/payment.py), before any
// transaction is opened in the graph, the plan lists the wallet's three transactions as not held whole in
// the cache, so links through them may be missing; opening two of them in the graph removes those two from
// the list. Of two overrides the user stores, the one for the wallet's received coin is applied (the
// plan's only link), and the one for a coin that isn't the wallet's is listed as one the plan couldn't
// apply, with that reason; both stay listed as the user's, with an undo. (A receipt the plan can't apply
// can't be recorded through the app: a custodian is always an exchange, which knows the user's identity.)
// The production build under the real CSP. Synthetic regtest data only.
import { pathToFileURL } from "node:url";

import { expect, type Page, test } from "@playwright/test";

import { openTab, startApp, stop, watchCsp } from "./app";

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
    await openTab(page, "Import");
    await page.locator("#new-wallet-name").fill("Hot wallet");
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Hot wallet"]);
    await page.locator("#kind-addresses").check();
    const mine = [chain.payer_address, chain.change_address, chain.received_address];
    await page.locator("#import-text").fill(mine.join("\n"));
    await page.locator("#preview-button").click();
    await page.locator("#import-button").click();
    await expect(page.locator("#import-result")).toContainText("Imported 3 new addresses.");
    await openTab(page, "Holdings");
    const holding = (address: string) => page.locator("#holdings-addresses tbody tr", { hasText: address });
    await expect(async () => {
      await openTab(page, "Holdings");
      await page.locator("#holdings-refresh").click();
      for (const address of mine) {
        await openTab(page, "Holdings");
        await expect(holding(address).locator(".scan")).toHaveText("scanned", { timeout: 2_000 });
      }
    }).toPass({ timeout: 60_000 });

    // Nothing opened in the graph yet: the plan covers every address through the tip, but holds none of
    // the wallet's transactions whole, and says links through them may be missing.
    await openTab(page, "Sell planner");
    const uncached = page.locator("#planner-uncached");
    const listed = async () => (await uncached.locator("li.txid").allTextContents()).sort();
    await expect(async () => {
      await openTab(page, "Sell planner");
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
      await openTab(page, "Graph");
      await page.locator("#graph-txid").fill(txid);
      await page.locator("#graph-open").click();
      await expect(page.locator("#graph-panel-txid")).toHaveText(txid);
    }
    await openTab(page, "Sell planner");
    await page.locator("#planner-refresh").click();
    await expect.poll(listed).toEqual([chain.funding_txid]);
    await expect(page.locator("#planner-partial")).toHaveCount(0); // Core sent each input's spent coin

    // Two overrides the user stores (through the API, which takes any coin and leaves the plan to decide
    // what each applies to): that the exchange can link the wallet's received coin, which the plan applies,
    // and that it can link the funding's output 1, the exchange's own coin (which the receipt spent), which
    // the plan can't apply, as the coin isn't the wallet's.
    const exchange = await post(page, "/api/entities", { name: "An exchange", kind: "exchange" });
    const override = async (txid: string, vout: number) => {
      const status = await page.evaluate(
        async (body) => {
          const response = await fetch("/api/tags/doxx-override", {
            method: "POST",
            headers: {
              Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}`,
              "Content-Type": "application/json",
            },
            body: JSON.stringify(body),
          });
          return response.status;
        },
        { txid, vout, entity_id: exchange, present: true },
      );
      expect(status).toBe(200);
    };
    const received = `${chain.receipt_txid}:0`;
    const theirs = `${chain.funding_txid}:1`; // harness.payment: the funding pays EXCHANGE at output 1
    await override(chain.receipt_txid, 0);
    await override(chain.funding_txid, 1);

    await openTab(page, "Sell planner");
    const unresolved = page.locator("#planner-unresolved");
    await expect(async () => {
      await openTab(page, "Sell planner");
      await page.locator("#planner-refresh").click();
      await expect(unresolved).toHaveCount(1, { timeout: 2_000 });
    }).toPass({ timeout: 30_000 });
    await expect(unresolved).toContainText("Some recorded receipts or overrides couldn't be applied:");
    const item = unresolved.locator("li");
    await expect(item).toHaveCount(1); // only the one on the exchange's coin
    await expect(item).toHaveText(`Your override for ${theirs} and An exchange: the coin isn't one of yours`);
    // The applied one is the only link in the plan: on the received coin, set by the user.
    const links = page.locator("#sell-planner .planner-utxos .planner-link");
    await expect(links).toHaveCount(1);
    const row = (outpoint: string) =>
      page.locator("#sell-planner .planner-utxos tbody tr", {
        has: page.locator("td.planner-outpoint", { hasText: new RegExp(`^${outpoint}$`) }),
      });
    // The wallet's two unspent coins are both still listed: the payment's change, unlinked, and the
    // received coin, with the link.
    await expect(page.locator("#sell-planner .planner-utxos tbody tr")).toHaveCount(2);
    await expect(row(`${chain.payment_txid}:1`).locator(".planner-link")).toHaveCount(0);
    await expect(row(`${chain.payment_txid}:1`)).toHaveCount(1);
    const link = row(received).locator(".planner-link");
    await expect(link).toHaveCount(1);
    await expect(link).toHaveClass(/planner-certain/);
    await expect(link).toContainText("An exchange");
    await expect(link).toContainText("set by you");
    // Both are listed as the user's, with an undo, the unresolved one too.
    const stored = page.locator("#planner-overrides li");
    await expect(stored).toHaveCount(2);
    await expect(stored.filter({ hasText: `${theirs}: An exchange can link it` })).toHaveCount(1);
    await expect(stored.filter({ hasText: `${received}: An exchange can link it` })).toHaveCount(1);
    await expect(page.locator("#planner-overrides .planner-undo-override")).toHaveCount(2);
    await expect(page.locator("#sell-planner")).not.toContainText(/private|clean/i); // T-505
    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
