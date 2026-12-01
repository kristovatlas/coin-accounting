// M6's 2025 opening allocation (ADR 0008 §6; PLAN §2 `opening_allocation_2025`): entered in the Events
// view with the method the user states and its lots, refused when malformed before anything is sent,
// listed with each lot's id, one of its lots chosen for a 2025 spend, and shown in the audit trail with the
// lot it replaced, in the API and the Reports view; a late allocation warned of on every report. The production build under the real CSP. Synthetic data only.
import { pathToFileURL } from "node:url";

import { expect, type Page, test } from "@playwright/test";

import { startApp, stop, watchCsp } from "./app";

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

test("a 2025 opening allocation is entered with its lots, one is chosen, and the audit trail shows it", async ({
  page,
}) => {
  const violations = await watchCsp(page);
  const app = await startApp();
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");
    // The UI has no form for custodial accounts yet (#319): one whose lots are chosen by hand, through the API.
    const [, exchange] = await api(page, "POST", "/api/entities", { name: "An exchange", kind: "exchange" });
    const [status] = await api(page, "POST", "/api/tax-accounts", {
      name: "Broker",
      kind: "custodial",
      entity_id: (exchange as { id: number }).id,
      automatic: false,
    });
    expect(status).toBe(201);
    await page.locator("#events-refresh").click();
    await expect(page.locator("#event-account option")).toHaveText(["Account…", "Broker"]);
    const rows = page.locator("#events-list tbody tr:not(.opening-row)");
    let sent = 0; // the events the page POSTs: a refused allocation is never sent
    page.on("request", (r) => {
      if (r.method() === "POST" && new URL(r.url()).pathname === "/api/events") sent += 1;
    });

    await page.locator("#event-kind").selectOption("buy");
    await page.locator("#event-account").selectOption({ label: "Broker" });
    await page.locator("#event-at").fill("2024-06-01T10:00");
    await page.locator("#event-btc").fill("0.001");
    await page.locator("#event-usd").fill("10.00");
    await page.locator("#event-add").click();
    await expect(rows).toHaveCount(1);
    const buy = (await rows.first().locator(".id").textContent()) ?? "";

    // The opening allocation: no BTC or USD of its own (its lots'), the method, and the lots.
    await page.locator("#event-kind").selectOption("opening_allocation_2025");
    await expect(page.locator("#event-btc")).toHaveCount(0);
    await expect(page.locator("#event-usd")).toHaveCount(0);
    await expect(page.locator("#opening-about")).toContainText("Rev. Proc. 2024-28");
    await expect(page.locator("#opening-traced")).toHaveCount(0); // a custodial account, not a coin-traced wallet
    // nothing the allocation's fields hold is kept by the browser's autofill (T-105)
    for (const input of await page.locator("#opening input:not([type=checkbox])").all())
      await expect(input).toHaveAttribute("autocomplete", "off");
    await page.locator("#event-at").fill("2025-01-03T10:00");
    await page.locator("#event-add").click();
    await expect(page.locator("#events-error")).toHaveText("Say how you allocated the basis: the method you used.");
    const method = "<b>by account</b>, oldest basis first <img src=x>"; // user text, shown as text (T-104)
    await page.locator("#opening-method").fill(method);
    const lot = page.locator("#opening-lots .opening-lot");
    await lot.nth(0).locator(".opening-btc").fill("0.0006");
    await lot.nth(0).locator(".opening-basis").fill("4.00");
    await lot.nth(0).locator(".opening-acquired").fill("2025-01-01"); // not before 2025
    await page.locator("#event-add").click();
    await expect(page.locator("#events-error")).toHaveText("Lot 1: enter when it was acquired, from 2009-01-03 (the first block) and before 2025.");
    await lot.nth(0).locator(".opening-acquired").fill("2020-06-01");
    await page.locator("#opening-add-lot").click();
    await lot.nth(1).locator(".opening-btc").fill("0.0004");
    await lot.nth(1).locator(".opening-basis").fill("6.00");
    await lot.nth(1).locator(".opening-acquired").fill("2022-06-01");
    await lot.nth(1).locator(".opening-loss").fill("5.00"); // a loss basis is a gift's
    await page.locator("#event-add").click();
    await expect(page.locator("#events-error")).toHaveText("Lot 2: a loss basis is a gift's: enter when it was received.");
    await lot.nth(1).locator(".opening-received").fill("2023-01-01");
    await expect(rows).toHaveCount(1);
    expect(sent).toBe(1); // only the buy: none of the refused allocations was sent
    await page.locator("#event-add").click();
    await expect(rows).toHaveCount(2);

    const allocation = rows.filter({ hasText: "2025 opening allocation" });
    await expect(allocation.locator(".btc")).toHaveText("0.00100000"); // its lots' sats
    await expect(allocation.locator(".usd")).toHaveText("10.00"); // and basis
    const opening = (await allocation.locator(".id").textContent()) ?? "";
    const listed = page.locator(".opening-row");
    await expect(listed.locator(".opening-method")).toHaveText(`Method stated: ${method}`);
    await expect(listed.locator(".opening-method b, .opening-method img")).toHaveCount(0);
    await expect(listed.locator(".opening-listed li")).toHaveText([
      `${opening}@1: 0.00060000 BTC, basis 4.00, acquired 2020-06-01`,
      `${opening}@2: 0.00040000 BTC, basis 6.00, acquired 2022-06-01, a gift received 2023-01-01, loss basis 5.00`,
    ]);

    // A 2025 spend takes the allocation's second lot, chosen by its id.
    await page.locator("#event-kind").selectOption("spend");
    await page.locator("#event-at").fill("2025-03-01T10:00");
    await page.locator("#event-btc").fill("0.0004");
    await page.locator("#event-usd").fill("30.00");
    await page.locator("#event-add").click();
    await expect(rows).toHaveCount(3);
    const spend = rows.filter({ hasText: "Spend" });
    await spend.locator(".choose").click();
    await expect(page.locator("#choose-lots")).toContainText("A lot of a 2025 opening allocation");
    await page.locator("#choose-lots-text").fill(`${opening}@2 0.0004`);
    await page.locator("#choose-lots-save").click();
    await expect(spend.locator(".choices")).toContainText(`${opening}@2 0.00040000 (chosen `);

    // The audit trail: the allocation on 2025-01-01, the lot it replaced, and the spend's lot.
    const [trailStatus, trail] = await api(page, "GET", "/api/reports/audit-trail?year=2025");
    expect(trailStatus).toBe(200);
    type Part = { lot: string; basis: string };
    type Move = { kind: string; event: number; on: string; replaced: Part[]; allocations: Part[] };
    const out = trail as { blocked?: unknown; movements: Move[]; opening_late: unknown[] };
    expect(out.blocked).toBeUndefined();
    expect(out.opening_late).toEqual([]); // made before the first 2025 spend
    expect(JSON.stringify(trail)).not.toContain("by account"); // the stated method stays out of the trail (T-702)
    const [first, second] = out.movements;
    expect([first.kind, String(first.event), first.on]).toEqual(["opening_allocation", opening, "2025-01-01"]);
    expect(first.replaced.map((p) => [p.lot, p.basis])).toEqual([[buy, "10.00"]]);
    expect(second.allocations.map((p) => [p.lot, p.basis])).toEqual([[`${opening}@2`, "6.00"]]);

    // The Reports view shows it: the lots replaced and allocated, and the dates whose basis moved.
    await page.locator("#report-year").selectOption("2025");
    await page.locator("#reports-refresh").click();
    const entry = page.locator(`#report-audit-trail .audit-entry[data-event="${opening}"]`);
    await expect(entry).toContainText(`Lots replaced${buy}: 0.00100000 BTC acquired 2024-06-01, basis 10.00`);
    await expect(entry).toContainText(`${opening}@2: 0.00040000 BTC acquired 2022-06-01, basis 6.00, a gift received 2023-01-01, loss basis 5.00`);
    await expect(entry).toContainText("Allocation made2025-01-03T10:00:00");
    const differs = page.locator("#report-audit-trail .audit-opening-differs li");
    await expect(differs).toHaveCount(3);
    await expect(differs.filter({ hasText: "Acquired 2024-06-01" })).toHaveText(
      "Acquired 2024-06-01: allocated 0.00000000 BTC, basis 0.00; replaced 0.00100000 BTC, basis 10.00",
    );
    // a gift's loss basis is shown on both sides
    await expect(differs.filter({ hasText: "Acquired 2022-06-01" })).toContainText("basis 6.00, loss basis 5.00; replaced");
    await expect(page.locator("#report-audit-trail")).not.toContainText(method); // the method stays out of the trail
    await expect(page.locator(".report-opening-late")).toHaveCount(0); // on no report: made in time

    // An allocation made after the user's first 2025 sale (here, the second broker's) is late: every report
    // warns of it (T-508).
    const [, other] = await api(page, "POST", "/api/tax-accounts", {
      name: "Second broker",
      kind: "custodial",
      entity_id: (exchange as { id: number }).id,
    });
    const secondBroker = (other as { id: number }).id;
    const event = (body: object) => api(page, "POST", "/api/events", { account: secondBroker, ...body });
    expect((await event({ kind: "buy", at: "2024-02-01T10:00:00Z", sats: 1_000, usd: "1.00" }))[0]).toBe(201);
    const [soldStatus, sold] = await event({ kind: "sell", at: "2025-02-01T10:00:00Z", sats: 100, usd: "1.00" });
    expect(soldStatus).toBe(201);
    const lateLots = [{ sats: 1_000, basis: "1.00", acquired: "2024-02-01" }];
    const [lateStatus, late] = await event({
      kind: "opening_allocation_2025",
      at: "2025-03-01T10:00:00Z",
      sats: 1_000,
      usd: "1.00",
      method: "<i>a second</i> broker's single lot",
      lots: lateLots,
    });
    expect(lateStatus).toBe(201);
    await page.locator("#reports-refresh").click();
    const warning =
      `Event ${(late as { id: number }).id}, the 2025 opening allocation, was made 2025-03-01T10:00:00+00:00, not before ` +
      `your first 2025 sale, disposition or transfer (event ${(sold as { id: number }).id}, 2025-02-01T10:00:00+00:00). ` +
      "Lateness alone doesn't stop the app using it, but the IRS may not accept it (Rev. Proc. 2024-28 §5.02).";
    for (const report of ["#report-8949", "#report-income", "#report-summary", "#report-holdings", "#report-audit-trail"])
      await expect(page.locator(`${report} .report-opening-late`)).toHaveText([warning]); // exactly one, on each
    for (const route of ["8949?year=2025", "income?year=2025", "summary?year=2025", "holdings?as_of=2025-12-31", "audit-trail?year=2025"]) {
      const [, report] = await api(page, "GET", `/api/reports/${route}`);
      expect(JSON.stringify(report)).not.toContain("broker's single lot"); // the stated method stays out (T-702)
    }

    // An allocation of fewer sats than its account held leaves the rest with no basis: every report is
    // blocked, and says either the earlier events or the allocation may be wrong (#559). A blocked report
    // still warns of the late allocation, which needs no figures (T-508).
    const [, third] = await api(page, "POST", "/api/tax-accounts", {
      name: "Third broker",
      kind: "custodial",
      entity_id: (exchange as { id: number }).id,
    });
    const thirdBroker = (third as { id: number }).id;
    const [boughtStatus] = await api(page, "POST", "/api/events", {
      account: thirdBroker,
      kind: "buy",
      at: "2024-03-01T10:00:00Z",
      sats: 2_000,
      usd: "2.00",
    });
    expect(boughtStatus).toBe(201);
    const [shortStatus, short] = await api(page, "POST", "/api/events", {
      account: thirdBroker,
      kind: "opening_allocation_2025",
      at: "2025-01-03T10:00:00Z",
      sats: 1_000,
      usd: "1.00",
      method: "half of it",
      lots: [{ sats: 1_000, basis: "1.00", acquired: "2024-03-01" }],
    });
    expect(shortStatus).toBe(201);
    const shortId = (short as { id: number }).id;
    await page.locator("#reports-refresh").click();
    const CORRECT =
      "Correct the account's events before 2025 (one missing, duplicated, or with the wrong amount or date), or the allocation.";
    const shortfall =
      `Event ${shortId}, the 2025 opening allocation, allocates fewer sats than its account held at the start of 2025, ` +
      `so the rest has no basis. ${CORRECT} ` +
      `Allocations can't be edited yet: clear any choice of lots naming event ${shortId}'s lots (such as ${shortId}@1), ` +
      "remove it under Events, enter it again, dated when you made the allocation it records, then choose its lots again by the new id.";
    for (const report of ["#report-8949", "#report-income", "#report-summary", "#report-holdings", "#report-audit-trail"]) {
      const named = page.locator(`${report} .report-blocked li`).filter({ hasText: `Event ${shortId},` });
      await expect(named).toHaveCount(1);
      await expect(named).toHaveText(shortfall);
      await expect(page.locator(`${report} .report-opening-late`)).toHaveText([warning]); // shown blocked too
      await expect(page.locator(report)).not.toContainText("half of it"); // its stated method stays out (T-702)
    }
    for (const route of ["8949?year=2025", "income?year=2025", "summary?year=2025", "holdings?as_of=2025-12-31", "audit-trail?year=2025"]) {
      const [, report] = await api(page, "GET", `/api/reports/${route}`);
      expect((report as { blocked?: unknown }).blocked).toBeDefined();
      expect(JSON.stringify(report)).not.toContain("half of it"); // nor a blocked report's JSON (T-702)
    }

    // One of more sats than its account held blocks every report too, with the same choice of remedies.
    const [, fourth] = await api(page, "POST", "/api/tax-accounts", {
      name: "Fourth broker",
      kind: "custodial",
      entity_id: (exchange as { id: number }).id,
    });
    const fourthBroker = (fourth as { id: number }).id;
    const [heldStatus] = await api(page, "POST", "/api/events", {
      account: fourthBroker,
      kind: "buy",
      at: "2024-04-01T10:00:00Z",
      sats: 1_000,
      usd: "1.00",
    });
    expect(heldStatus).toBe(201);
    const [overStatus, over] = await api(page, "POST", "/api/events", {
      account: fourthBroker,
      kind: "opening_allocation_2025",
      at: "2025-01-03T10:00:00Z",
      sats: 2_000,
      usd: "2.00",
      method: "twice what it held",
      lots: [{ sats: 2_000, basis: "2.00", acquired: "2024-04-01" }],
    });
    expect(overStatus).toBe(201);
    const overId = (over as { id: number }).id;
    await page.locator("#reports-refresh").click();
    const mismatch =
      `Event ${overId}, the 2025 opening allocation, allocates 0.00002000 BTC, but its account held 0.00001000 BTC at the start of 2025. ` +
      `${CORRECT} ` +
      `Allocations can't be edited yet: clear any choice of lots naming event ${overId}'s lots (such as ${overId}@1), ` +
      "remove it under Events, enter it again, dated when you made the allocation it records, then choose its lots again by the new id.";
    for (const report of ["#report-8949", "#report-income", "#report-summary", "#report-holdings", "#report-audit-trail"]) {
      const named = page.locator(`${report} .report-blocked li`).filter({ hasText: `Event ${overId},` });
      await expect(named).toHaveCount(1);
      await expect(named).toHaveText(mismatch);
    }

    // Last, as a wallet with no tracking start blocks the reports: the form warns of a coin-traced wallet's allocation.
    const [walletStatus] = await api(page, "POST", "/api/tax-accounts", { name: "Wallet", kind: "self_custody" });
    expect(walletStatus).toBe(201);
    await page.locator("#events-refresh").click();
    await page.locator("#event-kind").selectOption("opening_allocation_2025");
    await page.locator("#event-account").selectOption({ label: "Wallet" });
    await expect(page.locator("#opening-traced")).toContainText("coin-traced wallet");
    await page.locator("#event-account").selectOption({ label: "Broker" });
    await expect(page.locator("#opening-traced")).toHaveCount(0);
    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
