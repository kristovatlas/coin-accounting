// The sell planner's links through the user's own spends (PLAN §5, M4; THREAT_MODEL T-511; #611): the
// wallet pays an exchange's address and keeps the change, so the plan lists the change as the exchange's,
// certainly, as the output of a payment to it; the exchange then pays the wallet from its own coin, which
// no event records, so the plan lists that coin under "No known link" and suggests the receipt. Once the
// user records the withdrawal, the coin is linked as received from the exchange and the suggestion is
// gone. The production build under the real CSP. Synthetic regtest data only: the harness makes the
// coins and both transactions (e2e/harness/payment.py).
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

test("the sell planner links a payment's change certainly, and suggests an unrecorded receipt until it is recorded", async ({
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

    // The payment's first output is the exchange's address: tagged in the graph. The receipt is opened
    // too, so the cache holds both transactions whole.
    const exchange = await post(page, "/api/entities", { name: "An exchange", kind: "exchange" });
    const node = (id: string) => page.locator(`#graph-nodes [data-node="${id}"]`);
    await openTab(page, "Graph");
    await page.locator("#graph-txid").fill(chain.payment_txid);
    await page.locator("#graph-open").click();
    await expect(page.locator("#graph-panel-txid")).toHaveText(chain.payment_txid);
    await node(`out:${chain.payment_txid}:0`).click();
    await page.locator("#tag-owner").selectOption({ label: "An exchange" });
    await page.locator("#tag-save").click();
    await expect(page.locator("#tag-result")).toContainText("Tagged.");
    await expect(page.locator("#graph-panel-owner")).toContainText("An exchange");
    await page.locator("#graph-txid").fill(chain.receipt_txid);
    await page.locator("#graph-open").click();
    await expect(page.locator("#graph-panel-txid")).toHaveText(chain.receipt_txid);

    // The plan, once it covers every address through the tip (block 110).
    await openTab(page, "Sell planner");
    const groups = page.locator("#sell-planner .planner-group");
    const change = `${chain.payment_txid}:1`;
    const received = `${chain.receipt_txid}:0`;
    const row = (outpoint: string) =>
      page.locator("#sell-planner .planner-utxos tbody tr", {
        has: page.locator("td.planner-outpoint", { hasText: new RegExp(`^${outpoint}$`) }),
      });
    await expect(async () => {
      await openTab(page, "Sell planner");
      await page.locator("#planner-refresh").click();
      await expect(page.locator("#planner-as-of")).toHaveText("As of block 110.", { timeout: 2_000 });
      await expect(page.locator("#planner-incomplete")).toHaveCount(0, { timeout: 2_000 });
      await expect(row(change)).toHaveCount(1, { timeout: 2_000 });
      await expect(row(received)).toHaveCount(1, { timeout: 2_000 });
    }).toPass({ timeout: 60_000 });

    // The change: the exchange's, certainly, as the output of a payment to it (T-511).
    const known = groups.filter({ has: page.locator(".planner-set", { hasText: "Known to: An exchange" }) });
    await expect(known.locator("td.planner-outpoint")).toHaveText([change]);
    const link = row(change).locator(".planner-link", { hasText: "the output of a transaction they can link" });
    await expect(link).toHaveCount(1);
    await expect(link).toHaveClass(/planner-certain/);
    await expect(link.locator(".planner-confidence")).toHaveText("Certain");
    await expect(link).toContainText("An exchange");
    // From the payment itself (paid to them), not passed on from an earlier coin: a link passed on names
    // the coin it came from, and the same reason.
    await expect(link).toContainText(`transaction ${chain.payment_txid}`);
    await expect(link).not.toContainText("from coin");
    await expect(row(change).locator(".planner-link")).toHaveCount(1);
    // The received coin: no event records it, so no link, only a suggestion naming the receipt.
    const unlinked = groups.filter({ has: page.locator(".planner-set", { hasText: "No known link" }) });
    await expect(unlinked.locator("td.planner-outpoint")).toHaveText([received]);
    await expect(row(received).locator(".planner-link")).toHaveCount(0);
    const suggestion = page.locator("#planner-suggestions li");
    await expect(suggestion).toHaveCount(1);
    await expect(suggestion).toContainText(`${received} may be from An exchange (transaction ${chain.receipt_txid})`);
    await expect(page.locator("#sell-planner")).not.toContainText(/private|clean/i); // T-505

    // The user records the withdrawal (the UI has no form for custodial accounts yet, #319): the coin is
    // linked as received from the exchange, and the suggestion is gone.
    const accounts = await page.evaluate(async () => {
      const response = await fetch("/api/accounts", {
        headers: { Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}` },
      });
      return ((await response.json()) as { tax_accounts: { id: number; name: string }[] }).tax_accounts;
    });
    const wallet = accounts.find((a) => a.name === "Hot wallet")?.id;
    if (wallet === undefined) throw new Error("no Hot wallet account");
    const broker = await post(page, "/api/tax-accounts", {
      name: "Broker",
      kind: "custodial",
      entity_id: exchange,
      automatic: true,
    });
    await post(page, "/api/events", {
      kind: "withdrawal",
      account: broker,
      to: wallet,
      at: "2025-01-02T10:00:00Z",
      sats: 99_000, // the receipt's one output: harness.payment's FUNDING - FEE_SATS
      txid: chain.receipt_txid,
    });
    await openTab(page, "Sell planner");
    await page.locator("#planner-refresh").click();
    const receivedLink = row(received).locator(".planner-link", { hasText: "received from them" });
    await expect(receivedLink).toHaveClass(/planner-certain/);
    await expect(receivedLink).toContainText("An exchange");
    await expect(row(received).locator(".planner-link")).toHaveCount(1);
    await expect(page.locator("#planner-suggestions")).toHaveCount(0);
    await expect(page.locator("#planner-unmatched")).toHaveCount(0); // the withdrawal paid the wallet's coin
    await expect(known.locator("td.planner-outpoint")).toHaveCount(2); // the change and the received coin
    await expect(groups.filter({ has: page.locator(".planner-set", { hasText: "No known link" }) })).toHaveCount(0);
    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
