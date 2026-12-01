// The whole flow (PLAN Verification, "End-to-end", M7): import a descriptor, open a transaction in the
// graph, tag an address as an exchange's, record two purchases and a sale in the exchange's account through
// the Events form, and export the year's Form 8949. The account is in automatic mode with no standing order
// (ADR 0021 §1), so the statutory FIFO picks the sale's lots before the sale (ADR 0008): the 8949 row must
// show the earlier lot's basis and date, and no late choice. Each wallet gets its tracking start in the
// Coin tracing view first, so coin tracing doesn't block the reports (ADR 0041). The production build under
// the real CSP. Synthetic regtest data only: the harness mines to a public test address.
// The network guard's log must show no connection, name lookup or child process off loopback (F1–F3,
// T-305): the flow needs none. The graph expands forward along a spend the harness makes for it
// (e2e/harness/spend.py). Not covered yet (#494): a deposit to the exchange-tagged address feeding the sale.
import { readFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";

import { expect, type Page, test } from "@playwright/test";

import { MINED_TO, netFindings, startApp, stop, watchCsp } from "./app";

// A public BIP32 test vector's account key (no private key), as in import-addresses.spec.ts.
const TPUB =
  "tpubD6NzVbkrYhZ4XgiXtGrdW5XDAPFCL9h7we1vwNCpn8tGbBcgfVYjXyhWo4E1xkh56hjod1RhGjxbaTLV3X4FyWuejifB9jusQ46QzG87VKp";

/** A POST through the API with the page's own session: the UI has no form for custodial accounts yet
 * (#319). Throws on a refusal, so a setup step can't fail silently. */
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

test("a descriptor is imported, a transaction opened and tagged, and a sale's Form 8949 exported, its lots by FIFO in automatic mode", async ({
  page,
}) => {
  test.setTimeout(240_000); // the two waits below take up to 150 s, on top of start-up and import
  const violations = await watchCsp(page);
  const app = await startApp({ withSpend: true });
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");

    // 1. Import a descriptor into a new wallet.
    await page.locator("#new-wallet-name").fill("Cold wallet");
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Cold wallet"]);
    await page.locator("#kind-descriptor").check();
    await page.locator("#gap-limit").fill("3");
    await page.locator("#import-text").fill(`wpkh(${TPUB}/0/*)`);
    await page.locator("#preview-button").click();
    await expect(page.locator("#preview-new li")).toHaveCount(3);
    await page.locator("#import-button").click();
    await expect(page.locator("#import-result")).toHaveText("Imported the descriptor. Its addresses are being scanned.");

    // 2. An address with history (the miner's) in a second wallet, scanned, so the graph has a
    // transaction to open.
    await page.locator("#new-wallet-name").fill("Miner");
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Cold wallet", "Miner"]);
    await page.locator("#import-account").selectOption({ label: "Miner" });
    await page.locator("#kind-addresses").check();
    await page.locator("#import-text").fill(MINED_TO);
    await page.locator("#preview-button").click();
    await page.locator("#import-button").click();
    await expect(page.locator("#import-result")).toContainText("Imported 1 new address.");
    const row = page.locator("#holdings-addresses tbody tr", { hasText: MINED_TO });
    await expect(async () => {
      await page.locator("#holdings-refresh").click();
      await expect(row.locator(".scan")).toHaveText("scanned", { timeout: 2_000 });
    }).toPass({ timeout: 60_000 });
    const outpoint = (await page.locator("#holdings-utxos .txid").first().textContent())?.trim() ?? "";
    const [txid, vout] = outpoint.split(":");
    expect(txid).toMatch(/^[0-9a-f]{64}$/);

    // 3. Open it in the graph, and tag its output's address as an exchange's.
    const exchange = await post(page, "/api/entities", { name: "An exchange", kind: "exchange" });
    await page.locator("#graph-txid").fill(txid);
    await page.locator("#graph-open").click();
    await expect(page.locator("#graph-panel-txid")).toHaveText(txid);
    const output = page.locator(`#graph-nodes [data-node="out:${txid}:${vout}"]`);
    await output.click();
    await expect(page.locator("#graph-panel-owner")).toHaveText("Owner: You");
    await page.locator("#tag-owner").selectOption({ label: "An exchange" });
    await page.locator("#tag-save").click();
    await expect(page.locator("#tag-result")).toHaveText("Tag saved.");
    await expect(page.locator("#graph-panel-owner")).toContainText("An exchange");

    // 3b. Expand the graph forward along an edge: from a coinbase output the harness spent (to a script no
    // wallet imports, so the reports don't change) to the transaction that spent it.
    const spend = app.spend;
    if (!spend) throw new Error("the harness made no spend");
    const [fundingTxid, fundingVout] = spend.funding.split(":");
    await page.locator("#graph-txid").fill(fundingTxid);
    await page.locator("#graph-open").click();
    await expect(page.locator("#graph-panel-txid")).toHaveText(fundingTxid);
    await page.locator(`#graph-nodes [data-node="out:${fundingTxid}:${fundingVout}"]`).click();
    await page.locator("#graph-spender").click();
    await expect(page.locator("#graph-spender-state")).toHaveText("Spent");
    await page.locator("#graph-open-spender").click();
    await expect(page.locator(`#graph-nodes [data-node="tx:${spend.spending_txid}"]`)).toBeVisible();
    await expect(page.locator(`#graph-nodes [data-node="tx:${fundingTxid}"]`)).toBeVisible(); // the edge: both ends shown

    // 4. Each wallet's tracking start, in the Coin tracing view.
    await page.locator("#tracing-refresh").click();
    const starts = page.locator("#tracking-starts tbody tr");
    await expect(starts).toHaveCount(2);
    for (const name of ["Cold wallet", "Miner"]) {
      const wallet = starts.filter({ hasText: name });
      await wallet.getByLabel(`Tracking start for ${name} (UTC)`).fill("2024-01-01T00:00");
      await wallet.locator(".set-start").click();
      await expect(wallet.locator("td").nth(1)).toHaveText(/^2024-01-01T00:00:00/);
    }

    // 5. The exchange's account: custodial, automatic mode, no standing order. The UI has no form for
    // custodial accounts yet (#319), so it is made through the API; its events go through the Events form.
    const account = await post(page, "/api/tax-accounts", {
      name: "Broker",
      kind: "custodial",
      entity_id: exchange,
      automatic: true,
    });
    await page.locator("#events-refresh").click();
    const rows = page.locator("#events-list tbody tr");
    const record = async (kind: string, at: string, btc: string, usd: string, count: number) => {
      await page.locator("#event-kind").selectOption(kind);
      await page.locator("#event-account").selectOption({ label: "Broker" });
      await page.locator("#event-at").fill(at);
      await page.locator("#event-btc").fill(btc);
      await page.locator("#event-usd").fill(usd);
      await page.locator("#event-add").click();
      await expect(rows).toHaveCount(count);
    };
    await record("buy", "2025-01-02T10:00", "0.001", "50.00", 1); // $20.00 for 0.0004
    await record("buy", "2025-01-10T10:00", "0.001", "80.00", 2); // $32.00 for 0.0004: FIFO must not pick it
    await record("sell", "2025-03-01T10:00", "0.0004", "10.00", 3);
    const sale = (await rows.filter({ hasText: "Sell" }).locator(".id").innerText()).trim();
    expect(sale).toMatch(/^[0-9]+$/);

    // 6. The year's Form 8949 shows the sale, with no late choice, and downloads after the warning.
    // The sync may still be scanning the wallets' scripts after the re-tag (ADR 0048): retry until it
    // has, and the report isn't blocked.
    await page.locator("#report-year").selectOption("2025");
    const report = page.locator("#report-8949");
    await expect(async () => {
      await page.locator("#reports-refresh").click();
      await expect(report.locator(".form8949-box tbody tr")).toHaveCount(1, { timeout: 2_000 });
    }).toPass({ timeout: 90_000 });
    await expect(report.locator(".report-blocked")).toHaveCount(0);
    const hash = await report.locator(".envelope-input-hash").innerText();
    await report.locator(".export-download").click();
    await expect(report.locator(".export-confirm")).toContainText("outside the encrypted data volume");
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      report.locator(".export-confirm-download").click(),
    ]);
    const text = await readFile(await download.path(), "utf-8");
    const [boxRows, totals, late, envelope] = text.split("\r\n\r\n");
    // the earlier lot (FIFO): basis 20.00, acquired 2025-01-02, never the later lot's 32.00 and 2025-01-10
    expect(boxRows.split("\r\n")[1]).toContain(`"H","0.00040000 BTC","2025-01-02",2025-03-01,10.00,20.00,-10.00,"short","${sale}"`);
    expect(totals).toContain('"H",1,10.00,20.00,-10.00');
    // the late choices' header alone: automatic mode picked the lots by FIFO before the sale (no standing
    // order can be recorded yet, #319), and nothing was chosen late
    expect(late.startsWith('"late_event","identified_at"')).toBe(true);
    expect(late.split("\r\n")).toHaveLength(1);
    expect(envelope).toContain(`"account ${account}","kind=custodial; standing_method=none; automatic=yes; issues_1099da=no"`);
    expect(envelope).toContain(`"input_hash","${hash}"`);

    expect(await violations()).toEqual([]);
    expect(netFindings(app)).toEqual([]);
  } finally {
    await stop(app);
  }
});
