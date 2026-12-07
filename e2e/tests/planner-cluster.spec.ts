// The sell planner's inferred links and its likely-mix notice (PLAN §5, M4; THREAT_MODEL T-504, T-511;
// #611). The wallet pays an exchange from its address A; A's other coin is later spent together with a
// coin at its address B, so the plan links B's remaining coin to the exchange only as an inferred
// common-input heuristic, naming the co-spend and the coin at A it came through. Then A's third coin is
// spent with a coin nobody records into three outputs of one value, one to its address D: the plan lists
// that transaction as a likely mix nobody has marked and, because only the user's mark makes it mixing,
// keeps D's coin linked to the exchange as certain; the graph leaves the mixing box unticked, with a note,
// and withholds its co-spend suggestion because it looks like a CoinJoin. The production build under the real CSP.
// Synthetic regtest data only: the harness makes the coins and the transactions (e2e/harness/cluster.py).
import { pathToFileURL } from "node:url";

import { expect, test } from "@playwright/test";

import { openTab, startApp, stop, watchCsp } from "./app";

test("the sell planner infers a common-input link as a heuristic, and lists a likely mix nobody marked", async ({
  page,
}) => {
  test.setTimeout(240_000);
  const violations = await watchCsp(page);
  const app = await startApp({ withCluster: true });
  try {
    const chain = app.cluster;
    if (!chain) throw new Error("the harness made no cluster chain");
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");

    // The user's wallet holds the three addresses, scanned.
    await openTab(page, "Import");
    await page.locator("#new-wallet-name").fill("Hot wallet");
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Hot wallet"]);
    await page.locator("#kind-addresses").check();
    const mine = [chain.a_address, chain.b_address, chain.d_address];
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

    // The payment's output is the exchange's address: tagged in the graph.
    await page.evaluate(async () => {
      const response = await fetch("/api/entities", {
        method: "POST",
        headers: {
          Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ name: "An exchange", kind: "exchange" }),
      });
      if (response.status !== 201) throw new Error(`the entity was refused (${response.status})`);
    });
    const node = (id: string) => page.locator(`#graph-nodes [data-node="${id}"]`);
    const open = async (txid: string) => {
      await openTab(page, "Graph");
      await page.locator("#graph-txid").fill(txid);
      await page.locator("#graph-open").click();
      await expect(page.locator("#graph-panel-txid")).toHaveText(txid);
    };
    await open(chain.payment_txid);
    await node(`out:${chain.payment_txid}:0`).click();
    await page.locator("#tag-owner").selectOption({ label: "An exchange" });
    await page.locator("#tag-save").click();
    await expect(page.locator("#tag-result")).toContainText("Tagged.");
    await expect(page.locator("#graph-panel-owner")).toContainText("An exchange");
    // The co-spend of A's and B's coins, opened so the cache holds it whole.
    await open(chain.cospend_txid);
    // The mix: the wallet's third coin at A spent with one nobody records, into three outputs of one value. Its
    // co-spend suggestion is withheld, because it looks like a CoinJoin (T-504).
    await open(chain.mix_txid);
    await expect(page.locator("#graph-cospend-withheld")).toHaveText(
      /^This looks like a CoinJoin \(several outputs of one value\), so its other inputs aren't suggested\./,
    );
    await expect(page.locator("#graph-cospend-list .graph-cospend-item")).toHaveCount(0);
    // Detection only suggests the mixing flag, never sets it (ADR 0010): the box stays unticked, with a note.
    await expect(page.locator("#graph-mixing")).not.toBeChecked();
    await expect(page.locator("#graph-mixing-detected")).toContainText("nobody has marked it");

    // The plan, once it covers every address through the tip (block 111).
    await openTab(page, "Sell planner");
    const remaining = `${chain.funding_txid}:3`; // B's second coin
    const mixed = `${chain.mix_txid}:0`; // D's coin
    const row = (outpoint: string) =>
      page.locator("#sell-planner .planner-utxos tbody tr", {
        has: page.locator("td.planner-outpoint", { hasText: new RegExp(`^${outpoint}$`) }),
      });
    await expect(async () => {
      await openTab(page, "Sell planner");
      await page.locator("#planner-refresh").click();
      await expect(page.locator("#planner-as-of")).toHaveText("As of block 111.", { timeout: 2_000 });
      await expect(page.locator("#planner-incomplete")).toHaveCount(0, { timeout: 2_000 });
      await expect(row(remaining)).toHaveCount(1, { timeout: 2_000 });
      await expect(row(mixed)).toHaveCount(1, { timeout: 2_000 });
    }).toPass({ timeout: 60_000 });
    await expect(page.locator("#sell-planner .planner-utxos tbody tr")).toHaveCount(2); // every other coin is spent

    // B's remaining coin: the exchange's, but only inferred, by the common-input heuristic, through the
    // co-spend and the coin at A it spent (T-511: never shown as certain).
    const link = row(remaining).locator(".planner-link");
    await expect(link).toHaveCount(1);
    await expect(link).toHaveClass(/planner-inferred/);
    await expect(link).not.toHaveClass(/planner-certain/);
    await expect(link.locator(".planner-confidence")).toHaveText("Inferred");
    await expect(link).toContainText("An exchange");
    await expect(link).toContainText("spent together with a coin they can link");
    await expect(link.locator(".planner-heuristic")).toContainText("(common-input heuristic: a suggestion, not a fact)");
    await expect(link).toContainText(`transaction ${chain.cospend_txid}`);
    await expect(link).toContainText(`from coin ${chain.funding_txid}:1`);

    // D's coin, from the likely mix: A's third coin was the exchange's, so D's coin is too, and certainly:
    // the mix is unmarked, so it isn't counted as mixing (a marked mix passes links on only as inferred).
    const passed = row(mixed).locator(".planner-link");
    await expect(passed).toHaveCount(1);
    await expect(passed).toHaveClass(/planner-certain/);
    await expect(passed.locator(".planner-confidence")).toHaveText("Certain");
    await expect(passed).toContainText("An exchange");
    await expect(passed).toContainText("the output of a transaction they can link");
    await expect(passed).toContainText(`transaction ${chain.mix_txid}`);
    await expect(passed).toContainText(`from coin ${chain.funding_txid}:4`);
    await expect(passed.locator(".planner-heuristic")).toHaveCount(0);
    // The mix is listed for the user to mark.
    await expect(page.locator("#planner-detected-mixes")).toContainText("look like CoinJoins");
    await expect(page.locator("#planner-detected-mixes li")).toHaveText([chain.mix_txid]);
    await expect(page.locator("#sell-planner")).not.toContainText(/private|clean/i); // T-505
    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
