// M4's sell planner (PLAN §5): import an address with real regtest history, let the chain jobs scan it,
// and see its coins under "No known link" (never "private", T-505), with no basis figures: its wallet has
// no tracking start, so the reports, and the planner's basis, are blocked (T-509). Then record a withdrawal from an exchange whose transaction paid one of
// them: that coin is linked to the exchange, certainly, and its address's other coins by reuse (T-511).
// Then the user removes that link (an override), sees it listed with what it kept off, and undoes it.
// The production build under the real CSP. Synthetic regtest data only: the harness mines to a public
// test address.
import { pathToFileURL } from "node:url";

import { expect, test } from "@playwright/test";

import { MINED_TO, startApp, stop, watchCsp } from "./app";

test("the sell planner lists unlinked coins as no known link, and a recorded withdrawal links one certainly", async ({
  page,
}) => {
  const violations = await watchCsp(page);
  const app = await startApp();
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");
    await expect(page.locator("#planner-note")).toContainText("Known links only");

    await page.locator("#new-wallet-name").fill("Miner");
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Miner"]);
    await page.locator("#import-text").fill(MINED_TO);
    await page.locator("#preview-button").click();
    await page.locator("#import-button").click();
    await expect(page.locator("#import-result")).toContainText("Imported 1 new address.");

    // Refresh until the plan covers the scanned address: then it says nothing is missing for coverage.
    const groups = page.locator("#sell-planner .planner-group");
    await expect(async () => {
      await page.locator("#planner-refresh").click();
      await expect(page.locator("#planner-as-of")).toHaveText("As of block 101.", { timeout: 2_000 });
      await expect(page.locator("#planner-incomplete")).toHaveCount(0, { timeout: 2_000 });
      await expect(groups).toHaveCount(1, { timeout: 2_000 });
      // and the holdings read before and after the plan agree: no scan landed in between (#551); the
      // bases settle first (the plan shows before its second holdings read answers)
      await expect(
        page.locator("#planner-basis-blocked, #planner-basis-changed, #planner-basis-error, #planner-basis-note"),
      ).toHaveCount(1, { timeout: 2_000 });
      await expect(page.locator("#planner-basis-changed, #planner-basis-error")).toHaveCount(0, { timeout: 2_000 });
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

    // #551: the bases come from holdings read before and after the plan, shown only where both carry one
    // input hash. A change in between (here, the second reply's hash altered on its way to the page, as a
    // sync landing would change it) shows no figures and says to refresh; a refresh with both agreeing
    // shows the blocked notice again.
    // Each request is logged as it starts and once answered: holdings, then the plan, then holdings,
    // each one started only after the one before has answered.
    // the Undo's own load first settles, so none of its requests reach the routes below
    await expect(page.locator("#planner-basis-blocked")).toContainText("the reports are blocked");
    // The second holdings reply is held until the test has seen the new plan shown with no figures.
    let replies = 0;
    const order: string[] = [];
    let release = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    await page.route("**/api/reports/holdings**", async (route) => {
      order.push("holdings>");
      const response = await route.fetch();
      const body = (await response.json()) as { input_hash: string };
      replies += 1;
      if (replies === 2) {
        body.input_hash = "0".repeat(64);
        await held;
      }
      order.push("holdings<"); // logged before the page can have the answer, so before anything it starts
      await route.fulfill({ response, json: body });
    });
    await page.route("**/api/sell-planner", async (route) => {
      order.push("plan>");
      const response = await route.fetch();
      order.push("plan<");
      await route.fulfill({ response });
    });
    await page.locator("#planner-refresh").click();
    // while the second read is held: the plan is shown, every basis still loading, none shown
    await expect.poll(() => order).toEqual(["holdings>", "holdings<", "plan>", "plan<", "holdings>"]);
    await expect(page.locator("#sell-planner .planner-basis-loading")).toHaveCount(101);
    await expect(page.locator("#sell-planner .planner-basis, #sell-planner .planner-basis-none")).toHaveCount(0);
    await expect(page.locator("#planner-basis-blocked, #planner-basis-note, #planner-basis-changed")).toHaveCount(0);
    release();
    await expect(page.locator("#planner-basis-changed")).toContainText("your data changed while the plan loaded");
    await expect(page.locator("#planner-basis-blocked, #planner-basis-note, #planner-basis-error")).toHaveCount(0);
    // no figure on any row, only the placeholder (the coins are linked by now, so the whole planner)
    await expect(page.locator("#sell-planner .planner-basis, #sell-planner .planner-basis-none")).toHaveCount(0);
    await expect(page.locator("#sell-planner .planner-basis-hidden")).toHaveCount(101);
    expect(replies).toBe(2);
    expect(order).toEqual(["holdings>", "holdings<", "plan>", "plan<", "holdings>", "holdings<"]);
    await page.unroute("**/api/reports/holdings**");
    await page.unroute("**/api/sell-planner");
    await page.locator("#planner-refresh").click();
    await expect(page.locator("#planner-basis-blocked")).toContainText("the reports are blocked");

    // The date isn't in the hash: a second read on another date (as across midnight) doesn't agree either.
    // (The Miner's reports are blocked, with no date of their own: the second reply is given one.)
    let dated = 0;
    await page.route("**/api/reports/holdings**", async (route) => {
      const response = await route.fetch();
      const body = (await response.json()) as { as_of: string };
      dated += 1;
      if (dated === 2) body.as_of = "1999-12-31";
      await route.fulfill({ response, json: body });
    });
    await page.locator("#planner-refresh").click();
    await expect(page.locator("#planner-basis-changed")).toContainText("your data changed while the plan loaded");
    await expect(page.locator("#sell-planner .planner-basis, #sell-planner .planner-basis-none")).toHaveCount(0);
    expect(dated).toBe(2);
    await page.unroute("**/api/reports/holdings**");

    // #585: a failed first read with a good second shows no figures
    let failed = 0;
    await page.route("**/api/reports/holdings**", async (route) => {
      failed += 1;
      if (failed === 1) await route.fulfill({ status: 503, json: { detail: "busy" } });
      else await route.fulfill({ response: await route.fetch() });
    });
    await page.locator("#planner-refresh").click();
    // the Miner's second reply is blocked: nothing to match to the plan, so the blocked notice, not a refresh
    await expect(page.locator("#planner-basis-blocked")).toContainText("the reports are blocked");
    await expect(page.locator("#planner-basis-changed")).toHaveCount(0);
    expect(failed).toBe(2);
    await page.unroute("**/api/reports/holdings**");

    // ...and a second reply with figures after a failed first read asks for a refresh (the reply below is
    // the blocked one's envelope, given empty figures)
    const figures = (body: Record<string, unknown>, on: string | null) => {
      delete body.blocked;
      Object.assign(body, { rows: [], coins: [], late: [], replay_stopped: null });
      if (on !== null) body.as_of = on;
      return body;
    };
    let unread = 0;
    await page.route("**/api/reports/holdings**", async (route) => {
      unread += 1;
      if (unread === 1) return route.fulfill({ status: 503, json: { detail: "busy" } });
      const response = await route.fetch();
      await route.fulfill({ response, json: figures((await response.json()) as Record<string, unknown>, "2026-01-02") });
    });
    await page.locator("#planner-refresh").click();
    await expect(page.locator("#planner-basis-changed")).toContainText("couldn't be read before the plan loaded");
    await expect(page.locator("#sell-planner .planner-basis, #sell-planner .planner-basis-none")).toHaveCount(0);
    expect(unread).toBe(2);
    await page.unroute("**/api/reports/holdings**");

    // #585: a malformed first reply, with a good second, is an error too, never a refresh notice
    let first = 0;
    await page.route("**/api/reports/holdings**", async (route) => {
      first += 1;
      const response = await route.fetch();
      const body = (await response.json()) as { input_hash: string };
      if (first === 1) body.input_hash = "X";
      await route.fulfill({ response, json: body });
    });
    await page.locator("#planner-refresh").click();
    await expect(page.locator("#planner-basis-error")).toContainText("carries no valid input hash");
    await expect(page.locator("#planner-basis-changed, #planner-basis-blocked")).toHaveCount(0);
    expect(first).toBe(2);
    await page.unroute("**/api/reports/holdings**");

    // #585: a date that isn't one is an error on either reply, the other untouched: text that isn't a date, a
    // null date, a day the calendar doesn't have, and year 0 (the server's dates start at year 1)
    for (const [which, bad] of [
      [1, "x"],
      [1, null],
      [2, "2026-02-30"],
      [2, "0000-01-01"],
    ] as const) {
      let n = 0;
      await page.route("**/api/reports/holdings**", async (route) => {
        n += 1;
        const response = await route.fetch();
        const body = (await response.json()) as { as_of: string | null };
        if (n === which) body.as_of = bad;
        await route.fulfill({ response, json: body });
      });
      await page.locator("#planner-refresh").click();
      await expect(page.locator("#planner-basis-error")).toContainText("carries no valid date");
      await expect(page.locator("#planner-basis-changed, #planner-basis-blocked")).toHaveCount(0);
      expect(n).toBe(2);
      await page.unroute("**/api/reports/holdings**");
    }

    // #585: two replies with figures but no date never agree: an error, no figures
    let undated = 0;
    await page.route("**/api/reports/holdings**", async (route) => {
      undated += 1;
      const response = await route.fetch();
      await route.fulfill({ response, json: figures((await response.json()) as Record<string, unknown>, null) });
    });
    await page.locator("#planner-refresh").click();
    await expect(page.locator("#planner-basis-error")).toContainText("carries no valid date");
    await expect(page.locator("#planner-basis-changed")).toHaveCount(0);
    await expect(page.locator("#sell-planner .planner-basis, #sell-planner .planner-basis-none")).toHaveCount(0);
    expect(undated).toBe(2);
    await page.unroute("**/api/reports/holdings**");

    // #585: a reply whose hash isn't 64 hex digits is an error, never agreement, even after a failed first read
    let malformed = 0;
    await page.route("**/api/reports/holdings**", async (route) => {
      malformed += 1;
      if (malformed === 1) return route.fulfill({ status: 503, json: { detail: "busy" } });
      const response = await route.fetch();
      const body = (await response.json()) as { input_hash: string };
      body.input_hash = "X";
      await route.fulfill({ response, json: body });
    });
    await page.locator("#planner-refresh").click();
    await expect(page.locator("#planner-basis-error")).toContainText("carries no valid input hash");
    await expect(page.locator("#planner-basis-changed")).toHaveCount(0);
    await expect(page.locator("#sell-planner .planner-basis, #sell-planner .planner-basis-none")).toHaveCount(0);
    expect(malformed).toBe(2);
    await page.unroute("**/api/reports/holdings**");

    // #585: a load another one overtakes never asks for the plan. A refresh's first holdings read is held;
    // meanwhile an edit (removing a link) starts a newer load, which runs in full; once the held reply is
    // released, the older load stops. A refresh after that settles: two plan requests, the newer load's
    // and the refresh's, never the overtaken one's.
    let read = 0;
    let freeA = () => {};
    const heldA = new Promise<void>((resolve) => (freeA = resolve));
    await page.route("**/api/reports/holdings**", async (route) => {
      read += 1;
      if (read === 1) await heldA;
      await route.fulfill({ response: await route.fetch() });
    });
    let plans = 0;
    await page.route("**/api/sell-planner", async (route) => {
      plans += 1;
      await route.fulfill({ response: await route.fetch() });
    });
    await page.locator("#planner-refresh").click();
    await expect.poll(() => read).toBe(1);
    page.once("dialog", (d) => void d.accept());
    await received.locator(".planner-remove-link").click();
    await expect(page.locator("#planner-overrides li")).toHaveCount(1); // the newer load's plan is shown
    await expect.poll(() => read).toBe(3); // and both its holdings reads are made
    expect(plans).toBe(1);
    freeA();
    await page.locator("#planner-overrides .planner-undo-override").click(); // a load after the release
    await expect(page.locator("#planner-overrides")).toHaveCount(0);
    await expect(page.locator("#planner-basis-blocked")).toContainText("the reports are blocked");
    expect(plans).toBe(2);
    await page.unroute("**/api/reports/holdings**");
    await page.unroute("**/api/sell-planner");

    await page.locator("#planner-refresh").click();
    await expect(page.locator("#planner-basis-blocked")).toContainText("the reports are blocked");
    await expect(page.locator("#planner-basis-changed")).toHaveCount(0);
    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
