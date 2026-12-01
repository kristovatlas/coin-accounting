// The whole flow (PLAN Verification, "End-to-end", M7): import a descriptor, expand the graph along a
// wallet's coin (backward to the coinbase it came from, forward to its deposit to an exchange), tag the
// deposit's address as the exchange's, record the wallet's purchase and link it to the coin, record the
// deposit, two purchases and a sale in the exchange's account, and export the year's Form 8949. The
// account is in automatic mode with no standing order (ADR 0021 §1), so the statutory FIFO picks the
// sale's lot before the sale (ADR 0008): the deposited lot, the oldest, so the 8949 row shows its basis
// and date, and no late choice. Each wallet gets its tracking start in the Coin tracing view first
// (ADR 0041). The production build under the real CSP. Synthetic regtest data only: the harness makes
// the coin and the deposit on a chain with fixed block times (e2e/harness/deposit.py). The network
// guard's log must show no connection, name lookup or child process off loopback (F1–F3, T-305): the
// flow needs none. It ends by overriding the deposit's block time, then crossing it with a later
// purchase, so the reports show a chain-order block naming both events (ADR 0046, #461, #567).
import { readFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";

import { expect, type Page, test } from "@playwright/test";

import { netFindings, startApp, stop, watchCsp } from "./app";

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

test("a descriptor is imported, the graph expanded and a deposit address tagged, and a sale of the deposited lot exported on Form 8949, by FIFO in automatic mode, then every report blocked by a chain-order crossing (#461)", async ({
  page,
}) => {
  test.setTimeout(240_000); // the two waits below take up to 150 s, on top of start-up and import
  const violations = await watchCsp(page);
  const app = await startApp({ withDeposit: true });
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

    // 2. The wallet the harness funded (its one address), in a second wallet, scanned.
    const chain = app.deposit;
    if (!chain) throw new Error("the harness made no deposit");
    await page.locator("#new-wallet-name").fill("Hot wallet");
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Cold wallet", "Hot wallet"]);
    await page.locator("#import-account").selectOption({ label: "Hot wallet" });
    await page.locator("#kind-addresses").check();
    await page.locator("#import-text").fill(chain.wallet_address);
    await page.locator("#preview-button").click();
    await page.locator("#import-button").click();
    await expect(page.locator("#import-result")).toContainText("Imported 1 new address.");
    const row = page.locator("#holdings-addresses tbody tr", { hasText: chain.wallet_address });
    await expect(async () => {
      await page.locator("#holdings-refresh").click();
      await expect(row.locator(".scan")).toHaveText("scanned", { timeout: 2_000 });
    }).toPass({ timeout: 60_000 });

    // 3. Expand the graph from the transaction that funded the wallet: backward to the coinbase it spent,
    // forward to the deposit that spent the wallet's coin. Then tag the deposit's address as the
    // exchange's.
    const node = (id: string) => page.locator(`#graph-nodes [data-node="${id}"]`);
    const funded = `out:${chain.funding_txid}:0`;
    await page.locator("#graph-txid").fill(chain.funding_txid);
    await page.locator("#graph-open").click();
    await expect(page.locator("#graph-panel-txid")).toHaveText(chain.funding_txid);
    // backward: its input is block 1's coinbase output, whose transaction isn't loaded yet
    await expect(node(`tx:${chain.coinbase_txid}`)).toHaveCount(0);
    await node(`out:${chain.coinbase_txid}:0`).click();
    await page.locator("#graph-funding").click();
    await expect(page.locator("#graph-panel-txid")).toHaveText(chain.coinbase_txid);
    await expect(node(`tx:${chain.coinbase_txid}`)).toHaveCount(1);
    // forward: the wallet's coin, spent by the deposit
    await expect(node(`tx:${chain.deposit_txid}`)).toHaveCount(0);
    await node(funded).click();
    await expect(page.locator("#graph-panel-owner")).toHaveText("Owner: You");
    await page.locator("#graph-spender").click();
    await expect(page.locator("#graph-spender-state")).toHaveText("Spent");
    await page.locator("#graph-open-spender").click();
    await expect(page.locator("#graph-panel-txid")).toHaveText(chain.deposit_txid);
    await expect(node(`tx:${chain.deposit_txid}`)).toHaveCount(1);
    // the deposit's output: the exchange's address
    const exchange = await post(page, "/api/entities", { name: "An exchange", kind: "exchange" });
    await node(`out:${chain.deposit_txid}:0`).click();
    await page.locator("#tag-owner").selectOption({ label: "An exchange" });
    await page.locator("#tag-save").click();
    // an address the app didn't know yet: tagging it starts a scan of its history
    await expect(page.locator("#tag-result")).toHaveText("Tagged. The app is scanning this address's history.");
    await expect(page.locator("#graph-panel-owner")).toContainText("An exchange");

    // 4. Each wallet's tracking start, in the Coin tracing view: before the wallet's coin arrived, so
    // the coin must be linked to the acquisition it came from (step 6).
    await page.locator("#tracing-refresh").click();
    const starts = page.locator("#tracking-starts tbody tr");
    await expect(starts).toHaveCount(2);
    for (const name of ["Cold wallet", "Hot wallet"]) {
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
    const record = async (kind: string, name: string, at: string, btc: string, usd: string, count: number) => {
      await page.locator("#event-kind").selectOption(kind);
      await page.locator("#event-account").selectOption({ label: name });
      await page.locator("#event-at").fill(at);
      await page.locator("#event-btc").fill(btc);
      await page.locator("#event-usd").fill(usd);
      await page.locator("#event-add").click();
      await expect(rows).toHaveCount(count);
    };
    // the harness's "...+00:00" as the form's UTC time; Chrome writes whole minutes without seconds, and
    // Playwright refuses a value the input would rewrite
    const utc = (iso: string) => iso.slice(0, 19).replace(/:00$/, "");
    // the wallet's coin, bought at its block's time: 0.001 BTC for $49.50
    await record("p2p_buy", "Hot wallet", utc(chain.funded_at), "0.001", "49.50", 1);
    const bought = (await rows.filter({ hasText: "Buy (peer to peer)" }).locator(".id").innerText()).trim();
    expect(bought).toMatch(/^[0-9]+$/);
    await record("buy", "Broker", "2025-01-02T10:00", "0.001", "60.00", 2); // $24.00 for 0.0004
    await record("buy", "Broker", "2025-01-10T10:00", "0.001", "80.00", 3); // $32.00 for 0.0004

    // 6. The purchase arrived in the wallet's coin: link it, in the Coin tracing view.
    await page.locator("#tracing-refresh").click();
    await page.locator("#links-event").fill(bought);
    await page.locator("#links-show").click();
    await page.locator("#link-txid").fill(chain.funding_txid);
    await page.locator("#link-vout").fill("0");
    await page.locator("#link-btc").fill("0.001");
    await page.locator("#link-add-button").click();
    await expect(page.locator("#links tbody tr")).toHaveCount(1);

    // 7. The deposit to the exchange: 0.001 BTC leaves the wallet, 0.00099 reaches the Broker account and
    // 0.00001 is the network fee, whose basis stays with the lot (ADR 0043). The Events form has no
    // transaction field yet (#319), so it is recorded through the API, with the deposit's txid.
    const wallet = await page.locator("#event-account option", { hasText: "Hot wallet" }).getAttribute("value");
    const deposit = await post(page, "/api/events", {
      kind: "deposit",
      account: Number(wallet),
      to: account,
      at: chain.deposited_at,
      sats: 100_000,
      fee_sats: 1_000,
      txid: chain.deposit_txid,
    });
    await page.locator("#events-refresh").click();
    await expect(rows).toHaveCount(4);

    // 8. The sale. By FIFO it draws on the deposited lot, the oldest (2025-01-01): $49.50 of basis on
    // 0.00099 BTC, so $20.00 for 0.0004. Neither of the Broker's own buys ($24.00 and $32.00 for 0.0004),
    // so the date, the basis and the gain each tell the lot apart.
    await record("sell", "Broker", "2025-03-01T10:00", "0.0004", "10.00", 5);
    const sale = (await rows.filter({ hasText: "Sell" }).locator(".id").innerText()).trim();
    expect(sale).toMatch(/^[0-9]+$/);

    // 9. The year's Form 8949 shows the sale, with no late choice, and downloads after the warning.
    // The chain sync may not yet have covered the wallets' scripts to the tip (ADR 0048) or cached the
    // transactions the link and the deposit name (`services.named_txs`): retry until it has, and the
    // report isn't blocked.
    await page.locator("#report-year").selectOption("2025");
    const report = page.locator("#report-8949");
    await expect(async () => {
      await page.locator("#reports-refresh").click();
      await expect(report.locator(".form8949-box tbody tr")).toHaveCount(1, { timeout: 2_000 });
    }).toPass({ timeout: 90_000 });
    await expect(report.locator(".report-blocked")).toHaveCount(0);
    // The audit trail shows the deposit's recorded time, the one a choice of its lots would be judged
    // against (ADR 0046 §2): its block's time, which is also the moment it runs at here (#567).
    const recorded = page.locator(`#report-audit-trail .audit-entry[data-event="${deposit}"] dt`, { hasText: "Recorded time" });
    await expect(recorded).toHaveCount(1);
    const blockTime = new Date(chain.deposited_at).getTime();
    const recordedText = recorded.locator("xpath=following-sibling::dd[1]");
    const shown = (await recordedText.innerText()).trim();
    expect(shown).toMatch(/^\S+$/); // one time alone: no override, so it runs at its block's time
    expect(new Date(shown).getTime()).toBe(blockTime);
    const hash = await report.locator(".envelope-input-hash").innerText();
    await report.locator(".export-download").click();
    await expect(report.locator(".export-confirm")).toContainText("outside the encrypted data volume");
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      report.locator(".export-confirm-download").click(),
    ]);
    const text = await readFile(await download.path(), "utf-8");
    const [boxRows, totals, late, envelope] = text.split("\r\n\r\n");
    // the deposited lot (FIFO: the oldest): basis 20.00, acquired 2025-01-01, never a Broker buy's (24.00 on
    // 2025-01-02, 32.00 on 2025-01-10)
    expect(boxRows.split("\r\n")[1]).toContain(`"H","0.00040000 BTC","2025-01-01",2025-03-01,10.00,20.00,-10.00,"short","${sale}"`);
    expect(totals).toContain('"H",1,10.00,20.00,-10.00');
    // the late choices' header alone: automatic mode picked the lots by FIFO before the sale (no standing
    // order can be recorded yet, #319), and nothing was chosen late
    expect(late.startsWith('"late_event","identified_at"')).toBe(true);
    expect(late.split("\r\n")).toHaveLength(1);
    expect(envelope).toContain(`"account ${account}","kind=custodial; standing_method=none; automatic=yes; issues_1099da=no"`);
    expect(envelope).toContain(`"input_hash","${hash}"`);

    // 10. An override of the deposit's block time (ADR 0046 §6), a minute on, to the minute: the deposit
    // now runs at the override, but its recorded time stays its block's time (§2), and the audit trail
    // shows both (#567).
    const minute = new Date(blockTime + 60_000).toISOString().slice(0, 16); // `fill` takes no seconds
    await page.locator("#tracing-refresh").click();
    await page.locator("#override-txid").fill(chain.deposit_txid);
    await page.locator("#override-at").fill(minute);
    await page.locator("#override-set").click();
    await expect(page.locator("#block-times tbody tr")).toHaveCount(1);
    await expect(page.locator("#tracing-error")).toHaveCount(0);
    await page.locator("#reports-refresh").click();
    await expect(recordedText).toHaveText(/^\S+ \(it runs at \S+\)$/);
    const [, recordedAt, runsAt] = /^(\S+) \(it runs at (\S+)\)$/.exec((await recordedText.innerText()).trim()) ?? [];
    expect(new Date(recordedAt).getTime()).toBe(blockTime);
    expect(new Date(runsAt).getTime()).toBe(new Date(`${minute}:00Z`).getTime());

    // 11. A Broker purchase recorded at the override's moment: the deposit, which pays the Broker
    // account, would now run at or after it, so the ledger can't keep chain order and every report is
    // blocked, naming both events and the remedy (ADR 0046 §1, #461).
    const crossing = await post(page, "/api/events", {
      kind: "buy",
      account,
      at: `${minute}:00Z`,
      sats: 1_000,
      usd: "0.50",
    });
    await page.locator("#reports-refresh").click();
    const chainOrder =
      `Event ${deposit} can't run in chain order: its transaction would run after event ${crossing}, which is recorded ` +
      "at or after its block time (or your override of it), or brings a coin it spends. " +
      `Correct one of their timestamps, or unlink or correct event ${crossing}.`;
    // the block is the only item, and the report shows it instead of figures or an export
    for (const id of ["#report-8949", "#report-income", "#report-summary", "#report-holdings", "#report-audit-trail"]) {
      await expect(page.locator(`${id} .report-blocked li`), id).toHaveText([chainOrder]);
      await expect(page.locator(`${id} .report-blocked h4`), id).toHaveText("This report is blocked");
      await expect(page.locator(`${id} .report-export`), id).toHaveCount(0);
    }
    await expect(page.locator("#report-8949 .form8949-box")).toHaveCount(0);

    expect(await violations()).toEqual([]);
    expect(netFindings(app)).toEqual([]);
  } finally {
    await stop(app);
  }
});
