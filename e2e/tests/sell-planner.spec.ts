// M4's sell planner (PLAN §5): import an address with real regtest history, let the chain jobs scan it,
// and see its coins under "No known link" (never "private", T-505), with no basis figures: its wallet has
// no tracking start, so the reports, and the planner's basis, are blocked (T-509). Then record a withdrawal from an exchange whose transaction paid one of
// them: that coin is linked to the exchange, certainly, and its address's other coins by reuse (T-511).
// Then the user removes that link (an override), sees it listed with what it kept off, and undoes it;
// and adds a link to an employer who knows the user, which is certain, spreads by reuse, and is undone.
// Last, two withdrawals that link nothing (one naming no transaction, one whose transaction pays none of the
// wallet's coins) are each named by event number in their own notice.
// The production build under the real CSP. Synthetic regtest data only: the harness mines to a public
// test address.
import { pathToFileURL } from "node:url";

import { expect, test } from "@playwright/test";

import { MINED_TO, openTab, startApp, stop, watchCsp } from "./app";

test("the sell planner lists unlinked coins as no known link, and a recorded withdrawal links one certainly", async ({
  page,
}) => {
  const violations = await watchCsp(page);
  const app = await startApp();
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");
    await openTab(page, "Sell planner");
    await expect(page.locator("#planner-note")).toContainText("Known links only");

    await openTab(page, "Import");
    await page.locator("#new-wallet-name").fill("Miner");
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Miner"]);
    await page.locator("#import-text").fill(MINED_TO);
    await page.locator("#preview-button").click();
    await page.locator("#import-button").click();
    await expect(page.locator("#import-result")).toContainText("Imported 1 new address.");

    // Refresh until the plan covers the scanned address: then it says nothing is missing for coverage.
    await openTab(page, "Sell planner");
    const groups = page.locator("#sell-planner .planner-group");
    await expect(async () => {
      await openTab(page, "Sell planner");
      await page.locator("#planner-refresh").click();
      await expect(page.locator("#planner-as-of")).toHaveText("As of block 101.", { timeout: 2_000 });
      await expect(page.locator("#planner-incomplete")).toHaveCount(0, { timeout: 2_000 });
      await expect(groups).toHaveCount(1, { timeout: 2_000 });
    }).toPass({ timeout: 60_000 });

    // 101 coinbase outputs, none linked to anyone: "No known link", never "private" or "clean" (T-505).
    const unlinked = groups.filter({ has: page.locator(".planner-set", { hasText: "No known link" }) });
    await expect(unlinked).toHaveCount(1);
    await expect(unlinked.locator(".planner-utxos tbody tr")).toHaveCount(101);
    await expect(unlinked.locator(".planner-group-total")).toHaveText("5050.00000000 BTC in 101 outputs");
    await expect(page.locator("#sell-planner")).not.toContainText(/private|clean/i);
    // Basis and term come from the holdings report, which the Miner wallet blocks: it has no tracking start
    // (ADR 0041 §3). So no figures are shown, only the notice and a placeholder on each row, never a
    // made-up basis (T-509).
    await expect(page.locator("#planner-basis-blocked")).toContainText("the reports are blocked");
    await expect(page.locator("#planner-basis-note, #planner-basis-error")).toHaveCount(0);
    await expect(unlinked.locator(".planner-basis-hidden")).toHaveCount(101);
    await expect(unlinked.locator(".planner-basis, .planner-basis-none")).toHaveCount(0);
    // The graph hasn't cached the coinbase transactions, so links through them may be missing (T-511).
    await expect(page.locator("#planner-uncached")).toContainText("links through them may be missing");
    await expect(unlinked.locator(".planner-set")).toHaveText(
      "No known link (this plan may be missing links: see the notices above)",
    );

    const outpoint = (await unlinked.locator(".planner-utxos tbody tr .txid").first().textContent())?.trim() ?? "";
    const [txid] = outpoint.split(":");
    expect(txid).toMatch(/^[0-9a-f]{64}$/);

    // The UI has no form for custodial accounts yet (#319): an exchange and its account through the API,
    // with the page's own session (same origin, under the CSP), and a withdrawal from it into the Miner
    // wallet naming the coin's transaction.
    const created = await page.evaluate(async (paid: string) => {
      const headers = {
        Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}`,
        "Content-Type": "application/json",
      };
      const post = async (path: string, body: object) => {
        const response = await fetch(path, { method: "POST", headers, body: JSON.stringify(body) });
        return { status: response.status, body: (await response.json()) as { id?: number } };
      };
      const accounts = (await (await fetch("/api/accounts", { headers })).json()) as {
        tax_accounts: { id: number; name: string }[];
      };
      const miner = accounts.tax_accounts.find((t) => t.name === "Miner")?.id;
      const exchange = await post("/api/entities", { name: "An exchange", kind: "exchange" });
      const broker = await post("/api/tax-accounts", {
        name: "Broker",
        kind: "custodial",
        entity_id: exchange.body.id,
        automatic: true,
      });
      const withdrawal = await post("/api/events", {
        kind: "withdrawal",
        account: broker.body.id,
        to: miner,
        at: "2025-01-02T10:00:00Z",
        sats: 5_000_000_000,
        txid: paid,
      });
      return [exchange.status, broker.status, withdrawal.status];
    }, txid);
    expect(created).toEqual([201, 201, 201]);

    // Every coin is at the one address, so the withdrawn coin links the others too, by reuse.
    await openTab(page, "Sell planner");
    await page.locator("#planner-refresh").click();
    const linked = groups.filter({ has: page.locator(".planner-set", { hasText: "Known to: An exchange" }) });
    await expect(linked).toHaveCount(1);
    await expect(groups.filter({ has: page.locator(".planner-set", { hasText: "No known link" }) })).toHaveCount(0);
    // the withdrawn coin's own row (every reuse link names this outpoint as its source)
    const coin = linked.locator(".planner-utxos tbody tr", {
      has: page.locator("td.planner-outpoint", { hasText: new RegExp(`^${outpoint}$`) }),
    });
    await expect(coin).toHaveCount(1);
    const received = coin.locator(".planner-link", { hasText: "received from them" });
    await expect(received).toHaveCount(1);
    await expect(received).toHaveClass(/planner-certain/);
    await expect(received.locator(".planner-confidence")).toHaveText("Certain");
    await expect(received).toContainText("An exchange");
    await expect(page.locator("#planner-unmatched")).toHaveCount(0); // the withdrawal paid the wallet's coin
    await expect(page.locator("#sell-planner")).not.toContainText(/private|clean/i); // linked, too (T-505)

    // The user's override (ADR 0010: manual overrides persist): "they can't link this" removes the
    // exchange from the withdrawn coin; the plan lists the override and the links it kept off (T-511),
    // and Undo gives the rules back the coin.
    const row = page.locator("#sell-planner .planner-utxos tbody tr", {
      has: page.locator("td.planner-outpoint", { hasText: new RegExp(`^${outpoint}$`) }),
    });
    // a certain link: removing it is asked first, naming the owner (T-511)
    const asked: string[] = [];
    page.once("dialog", (d) => {
      asked.push(d.message());
      void d.accept();
    });
    await openTab(page, "Sell planner");
    await received.locator(".planner-remove-link").click();
    await expect(page.locator("#planner-overrides li")).toHaveCount(1);
    expect(asked).toHaveLength(1);
    expect(asked[0]).toContain("An exchange is certain");
    await expect(page.locator("#planner-overrides li")).toContainText(`${outpoint}: An exchange can't link it`);
    await expect(page.locator("#planner-suppressed")).toContainText(`${outpoint}: An exchange (certain, received from them, as you recorded)`);
    await expect(row.locator(".planner-link", { hasText: "received from them" })).toHaveCount(0);
    // the coin says what was removed, and its group isn't a plain "No known link"
    await expect(row.locator(".planner-removed")).toContainText("Removed by you: An exchange (certain, received from them, as you recorded)");
    await expect(groups.filter({ has: page.locator(".planner-set", { hasText: "after your removals" }) })).toHaveCount(1);
    await expect(groups.filter({ has: page.locator(".planner-set", { hasText: /^No known link$/ }) })).toHaveCount(0);
    await expect(page.locator("#planner-edit-error")).toHaveCount(0);
    await page.locator("#planner-overrides .planner-undo-override").click();
    await expect(page.locator("#planner-overrides")).toHaveCount(0);
    await expect(page.locator("#planner-suppressed")).toHaveCount(0);
    await expect(row.locator(".planner-link", { hasText: "received from them" })).toHaveClass(/planner-certain/);
    await expect(row.locator(".planner-removed")).toHaveCount(0);

    // The other override (ADR 0010): "someone else can link this" adds a certain link, set by the user,
    // which spreads by reuse to the address's other coins (T-511). The owner list is read when the view
    // opens, so the page is reloaded (the session stays in this tab) after the employer is added.
    const employer = await page.evaluate(async () => {
      const response = await fetch("/api/entities", {
        method: "POST",
        headers: {
          Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ name: "An employer", kind: "employer" }),
      });
      return response.status;
    });
    expect(employer).toBe(201);
    // the reload starts a new document, with a new `__csp`: check the first one's events before it
    expect(await violations()).toEqual([]);
    await page.reload();
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");
    await openTab(page, "Sell planner");
    await expect(row).toHaveCount(1);
    await row.getByLabel("Who can link this coin").selectOption({ label: "An employer" });
    await row.locator(".planner-add-link button").click();
    await expect(page.locator("#planner-overrides li")).toContainText(`${outpoint}: An employer can link it`);
    const added = row.locator(".planner-link", { hasText: "set by you" });
    await expect(added).toHaveCount(1);
    await expect(added).toContainText("An employer");
    await expect(added).toHaveClass(/planner-certain/);
    await expect(added.locator(".planner-remove-link")).toHaveCount(0); // undone from the overrides list only
    const spread = page.locator("#sell-planner .planner-link", { hasText: "at an address that holds a coin they can link" });
    await expect(spread.filter({ hasText: "An employer" }).first()).toHaveClass(/planner-certain/);
    await expect(page.locator("#planner-edit-error")).toHaveCount(0);
    await page.locator("#planner-overrides .planner-undo-override").click();
    await expect(page.locator("#planner-overrides")).toHaveCount(0);
    await expect(page.locator("#sell-planner .planner-link", { hasText: "An employer" })).toHaveCount(0);
    // Two withdrawals that link nothing, each named in its own notice (T-511, #611): one names no
    // transaction, and one names a transaction that pays none of the Miner wallet's coins.
    const ids = await page.evaluate(async () => {
      const headers = {
        Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}`,
        "Content-Type": "application/json",
      };
      const accounts = (await (await fetch("/api/accounts", { headers })).json()) as {
        tax_accounts: { id: number; name: string }[];
      };
      const id = (name: string) => accounts.tax_accounts.find((t) => t.name === name)?.id;
      const withdraw = async (txid: string | null) => {
        const body = { kind: "withdrawal", account: id("Broker"), to: id("Miner"), at: "2025-01-03T10:00:00Z", sats: 1_000 };
        const response = await fetch("/api/events", {
          method: "POST",
          headers,
          body: JSON.stringify(txid === null ? body : { ...body, txid }),
        });
        return { status: response.status, id: ((await response.json()) as { id?: number }).id };
      };
      return [await withdraw(null), await withdraw("11".repeat(32))];
    });
    expect(ids.map((r) => r.status)).toEqual([201, 201]);
    await openTab(page, "Sell planner");
    await page.locator("#planner-refresh").click();
    await expect(page.locator("#planner-no-txid")).toContainText("name no transaction");
    await expect(page.locator("#planner-no-txid li")).toHaveText([String(ids[0].id)]);
    await expect(page.locator("#planner-unmatched")).toContainText("pay none of their wallet's coins");
    await expect(page.locator("#planner-unmatched li")).toHaveText([String(ids[1].id)]);
    // the withdrawal that did pay a coin still links it
    await expect(row.locator(".planner-link", { hasText: "received from them" })).toHaveClass(/planner-certain/);
    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
