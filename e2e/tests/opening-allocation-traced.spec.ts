// A coin-traced wallet's 2025 opening allocation (ADR 0041 §5, ADR 0052; T-509; #624), the main path in
// the UI: a wallet whose coins arrived before its tracking start draws them from its pool, one of them
// linked to the purchase it came from. An allocation that claims the linked coin too is blocked, and the
// Reports view says the linked BTC keep their lots; once it is removed and one of the rest is entered in
// the Events view, the reports are unblocked, and the holdings and the sell planner show the allocated lot
// on the drawn coins and the purchase's lot on the linked one. The production build under the real CSP.
// Synthetic regtest data only: the harness mines blocks 2 to 101 to a public test address on fixed block
// times in December 2024 (e2e/harness/deposit.py), so the wallet that imports it holds 100 coins of 50 BTC
// received before 2025.
import { pathToFileURL } from "node:url";

import { expect, type Page, test } from "@playwright/test";

import { MINED_TO, openTab, startApp, stop, watchCsp } from "./app";

/** A call to the app's API with the page's own session (same origin, under the CSP). */
async function api(page: Page, method: "GET" | "POST", path: string, body?: object): Promise<[number, unknown]> {
  return page.evaluate(
    async ([m, p, b]) => {
      const response = await fetch(p, {
        method: m,
        headers: {
          Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}`,
          "Content-Type": "application/json",
        },
        body: b === undefined ? undefined : JSON.stringify(b),
      });
      return [response.status, await response.json()] as [number, unknown];
    },
    [method, path, body] as const,
  );
}

test("a coin-traced wallet's opening allocation replaces its drawn coins' lots and keeps the linked one", async ({
  page,
}) => {
  test.setTimeout(480_000); // above the four retry windows below (60 + 90 + 90 + 60 s), start-up and the UI steps
  const violations = await watchCsp(page);
  const app = await startApp({ withDeposit: true }); // blocks 2 to 101 at fixed times in December 2024
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");

    // 1. The wallet.
    await openTab(page, "Import");
    await page.locator("#new-wallet-name").fill("Miner");
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Miner"]);

    // 2. Its tracking start, after its coins arrived: those no link covers draw from its pool (ADR 0041 §4).
    // Set before the import, whose sync then caches the transactions paying a traced wallet (a start set
    // later waits for the next block's sync, which regtest never mines).
    await openTab(page, "Coin tracing");
    await page.locator("#tracing-refresh").click();
    const start = page.locator("#tracking-starts tbody tr").filter({ hasText: "Miner" });
    await start.getByLabel("Tracking start for Miner (UTC)").fill("2025-06-01T00:00");
    await start.locator(".set-start").click();
    await expect(start.locator("td").nth(1)).toHaveText(/^2025-06-01T00:00:00/);

    // The miner's address, scanned.
    await openTab(page, "Import");
    await page.locator("#import-text").fill(MINED_TO);
    await page.locator("#preview-button").click();
    await page.locator("#import-button").click();
    await expect(page.locator("#import-result")).toContainText("Imported 1 new address.");
    await openTab(page, "Holdings");
    const address = page.locator("#holdings-addresses tbody tr", { hasText: MINED_TO });
    await expect(async () => {
      await openTab(page, "Holdings");
      await page.locator("#holdings-refresh").click();
      await expect(address.locator(".scan")).toHaveText("scanned", { timeout: 2_000 });
    }).toPass({ timeout: 60_000 });

    // 3. The purchase the coins came from, before them: 5,000 BTC for $5,000.00, $1.00 a BTC.
    await openTab(page, "Events");
    await page.locator("#events-refresh").click();
    const rows = page.locator("#events-list tbody tr:not(.opening-row)");
    await page.locator("#event-kind").selectOption("p2p_buy");
    await page.locator("#event-account").selectOption({ label: "Miner" });
    await page.locator("#event-at").fill("2024-06-01T10:00");
    await page.locator("#event-btc").fill("5000");
    await page.locator("#event-usd").fill("5000.00");
    await page.locator("#event-add").click();
    await expect(rows).toHaveCount(1);
    const buy = ((await rows.first().locator(".id").textContent()) ?? "").trim();
    expect(buy).toMatch(/^[0-9]+$/);

    // 4. One coin (the oldest) linked to it in the Coin tracing view: 50 BTC of its lot are on that coin by
    // a link, the other 4,950 BTC drawn by the other 99 coins.
    const [utxoStatus, utxoBody] = await api(page, "GET", "/api/utxos");
    expect(utxoStatus).toBe(200);
    const utxos = (utxoBody as { utxos: { txid: string; vout: number; sats: number; height: number }[] }).utxos;
    expect(utxos).toHaveLength(100);
    const [oldest] = [...utxos].sort((a, b) => a.height - b.height);
    expect(oldest.sats).toBe(5_000_000_000);
    const linked = `${oldest.txid}:${oldest.vout}`;
    await openTab(page, "Coin tracing");
    await page.locator("#tracing-refresh").click();
    await page.locator("#links-event").fill(buy);
    await page.locator("#links-show").click();
    await page.locator("#link-txid").fill(oldest.txid);
    await page.locator("#link-vout").fill(String(oldest.vout));
    await page.locator("#link-btc").fill("50");
    await page.locator("#link-add-button").click();
    await expect(page.locator("#links tbody tr")).toHaveCount(1);

    // 5. An allocation of all 5,000 BTC, in the Events view: it can't replace the linked 50.
    const allocate = async (btc: string, basis: string, count: number): Promise<string> => {
      await openTab(page, "Events");
      await page.locator("#events-refresh").click();
      await page.locator("#event-kind").selectOption("opening_allocation_2025");
      await page.locator("#event-account").selectOption({ label: "Miner" });
      await expect(page.locator("#opening-traced")).toContainText("Coins that trace back to your links keep their lots");
      await page.locator("#event-at").fill("2025-01-03T10:00");
      await page.locator("#opening-method").fill("the wallet's unused basis, by its coins");
      const lot = page.locator("#opening-lots .opening-lot").first();
      await lot.locator(".opening-btc").fill(btc);
      await lot.locator(".opening-basis").fill(basis);
      await lot.locator(".opening-acquired").fill("2020-06-01");
      await page.locator("#event-add").click();
      await expect(rows).toHaveCount(count);
      const row = rows.filter({ hasText: "2025 opening allocation" });
      return ((await row.locator(".id").textContent()) ?? "").trim();
    };
    const tooMuch = await allocate("5000", "5000.00", 2);
    expect(tooMuch).toMatch(/^[0-9]+$/);

    // The Reports view's block names the linked BTC it can't replace (`opening_mismatch` with `linked`).
    // The chain sync may not yet cover the wallet's script to the tip (ADR 0048): retry until the block shows.
    await openTab(page, "Reports");
    await page.locator("#report-year").selectOption("2025");
    const trail = page.locator("#report-audit-trail");
    await expect(async () => {
      await openTab(page, "Reports");
      await page.locator("#reports-refresh").click();
      await expect(trail.locator(".report-blocked")).toContainText(
        `Event ${tooMuch}, the 2025 opening allocation, allocates 5000.00000000 BTC, but its coin-traced wallet held only 4950.00000000 BTC at the start of 2025 that it can replace. The other 50.00000000 BTC trace back to your links`,
        { timeout: 2_000 },
      );
    }).toPass({ timeout: 90_000 });

    // 6. Removed, and the 4,950 BTC it can replace allocated instead ($4,950.00, the basis it replaces).
    await openTab(page, "Events");
    await page.locator("#events-refresh").click();
    await rows.filter({ hasText: "2025 opening allocation" }).locator(".remove").click();
    await expect(rows).toHaveCount(1);
    const opening = await allocate("4950", "4950.00", 2);
    expect(opening).toMatch(/^[0-9]+$/);
    expect(opening).not.toBe(tooMuch);

    // 7. The reports are unblocked, and the audit trail shows the drawn part of the purchase replaced.
    await openTab(page, "Reports");
    const entry = trail.locator(`.audit-entry[data-event="${opening}"]`);
    await expect(async () => {
      await openTab(page, "Reports");
      await page.locator("#reports-refresh").click();
      await expect(entry).toHaveCount(1, { timeout: 2_000 });
    }).toPass({ timeout: 90_000 });
    await expect(page.locator(".report-blocked")).toHaveCount(0);
    await expect(entry).toContainText(`Lots replaced${buy}: 4950.00000000 BTC acquired 2024-06-01, basis 4950.00`);
    await expect(entry).toContainText(`${opening}@1: 4950.00000000 BTC acquired 2020-06-01, basis 4950.00`);

    // 8. The holdings: the allocated lot on each drawn coin ($50.00 each), the purchase's on the linked one.
    const [holdingsStatus, holdingsBody] = await api(page, "GET", "/api/reports/holdings?as_of=2025-12-31");
    expect(holdingsStatus).toBe(200);
    await openTab(page, "Events");
    const held = holdingsBody as { blocked?: unknown; coins: { outpoint: string; lot: string; sats: number; basis: string }[] };
    expect(held.blocked).toBeUndefined();
    expect(held.coins).toHaveLength(100);
    expect(held.coins.filter((c) => c.outpoint === linked).map((c) => [c.lot, c.sats, c.basis])).toEqual([
      [buy, 5_000_000_000, "50.00"],
    ]);
    const drawn = held.coins.filter((c) => c.outpoint !== linked);
    expect(drawn).toHaveLength(99);
    expect(new Set(drawn.map((c) => `${c.lot} ${c.sats} ${c.basis}`))).toEqual(
      new Set([`${opening}@1 5000000000 50.00`]),
    );

    // 9. The sell planner shows the same lots on the coins.
    await openTab(page, "Sell planner");
    const coins = page.locator("#sell-planner .planner-utxos tbody tr");
    await expect(async () => {
      await openTab(page, "Sell planner");
      await page.locator("#planner-refresh").click();
      await expect(page.locator("#planner-basis-blocked")).toHaveCount(0, { timeout: 2_000 });
      await expect(page.locator("#sell-planner .planner-basis")).toHaveCount(100, { timeout: 2_000 });
    }).toPass({ timeout: 60_000 });
    await expect(coins.filter({ hasText: linked }).locator(".planner-basis")).toContainText(`lot ${buy})`);
    await expect(coins.filter({ hasText: `lot ${opening}@1)` })).toHaveCount(99);
    await expect(coins.filter({ hasText: `lot ${opening}@1)` }).first().locator(".planner-basis")).toHaveText(
      `$50.00 basis, long-term (acquired 2020-06-01, lot ${opening}@1)`,
    );
    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
