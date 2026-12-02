// M6's coin tracing screens (ADR 0041, ADR 0046 §6, #293): set and clear a wallet's tracking start;
// open an event's links, see malformed links refused before anything is sent, add a link and remove it,
// and see a failed open clear the old event's panel; see a block-time override refused for a malformed
// txid (in the page) and for a transaction the chain cache doesn't hold (by the app, in its words), then
// set one for a cached transaction and withdraw it. The production build under the real CSP. Synthetic
// data only: the harness mines to a public test address.
import { pathToFileURL } from "node:url";

import { expect, type Page, test } from "@playwright/test";

import { MINED_TO, startApp, stop, watchCsp } from "./app";

/** A POST through the API with the page's own session (same origin, under the CSP). Throws on a refusal,
 * so a setup step can't fail silently. */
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

test("a wallet's tracking start is set and cleared, an event's links open, and bad input is refused", async ({
  page,
}) => {
  const violations = await watchCsp(page);
  // T-105: no txid in any URL the app requests (a URL can land in the browser's history, off the volume).
  const urls: string[] = [];
  page.on("request", (request) => urls.push(request.url())); // the app's own API calls are checked below
  const app = await startApp();
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");
    await expect(page.locator("#tracing")).toContainText("No self-custody wallet yet.");

    await page.locator("#new-wallet-name").fill("Cold wallet");
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Cold wallet"]);
    await page.locator("#tracing-refresh").click();

    // The tracking start: none, set, then cleared.
    const row = page.locator("#tracking-starts tbody tr");
    await expect(row).toHaveCount(1);
    await expect(row.locator("td").nth(1)).toHaveText("none");
    await expect(row.locator(".clear-start")).toHaveCount(0);
    await row.getByLabel("Tracking start for Cold wallet (UTC)").fill("2025-01-01T00:00");
    await row.locator(".set-start").click();
    await expect(row.locator("td").nth(1)).toHaveText(/^2025-01-01T00:00:00(\+00:00|Z)$/);
    await row.locator(".clear-start").click();
    await expect(row.locator("td").nth(1)).toHaveText("none");

    // An event's links: none yet; a malformed link is refused in the page.
    const account = await page.evaluate(async () => {
      const response = await fetch("/api/accounts", {
        headers: { Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}` },
      });
      return ((await response.json()) as { tax_accounts: { id: number }[] }).tax_accounts[0]?.id;
    });
    const buy = await post(page, "/api/events", {
      kind: "buy",
      account,
      at: "2025-01-02T10:00:00Z",
      sats: 100_000,
      usd: "50.00",
    });
    await page.locator("#links-event").fill("zero");
    await page.locator("#links-show").click();
    await expect(page.locator("#tracing-error")).toHaveText("Enter the event's number, as the Events list shows it.");
    await page.locator("#links-event").fill(String(buy));
    await page.locator("#links-show").click();
    await expect(page.locator("#links-panel")).toContainText(`Event ${buy}`);
    await expect(page.locator("#links-panel")).toContainText("No links.");
    await expect(page.locator("#tracing-error")).toHaveCount(0);
    // T-105: the link fields exist only while a panel is open, so they are checked here.
    for (const id of ["#link-txid", "#link-vout", "#link-btc"]) {
      await expect(page.locator(id), id).toHaveAttribute("autocomplete", "off");
      await expect(page.locator(id), id).toHaveAttribute("spellcheck", "false");
    }
    await page.locator("#link-txid").fill("ab".repeat(31));
    await page.locator("#link-add-button").click();
    await expect(page.locator("#tracing-error")).toHaveText("A transaction id is 64 lowercase hex characters.");
    await page.locator("#link-txid").fill("ab".repeat(32));
    await page.locator("#link-add-button").click();
    await expect(page.locator("#tracing-error")).toHaveText("Enter the output's number (0 or more).");
    await page.locator("#link-vout").fill("1e2"); // not output 100
    await page.locator("#link-add-button").click();
    await expect(page.locator("#tracing-error")).toHaveText("Enter the output's number (0 or more).");
    await page.locator("#link-vout").fill("0");
    await page.locator("#link-btc").fill("1,5");
    await page.locator("#link-add-button").click();
    await expect(page.locator("#tracing-error")).toHaveText("Enter the amount the link covers, in BTC.");

    // A link is added (no chain data needed: the purchase arrived in a self-custody wallet), listed as the
    // user's, and removed. An uppercase txid is taken in lowercase.
    await page.locator("#link-txid").fill("AB".repeat(32));
    await page.locator("#link-btc").fill("0.0005");
    await page.locator("#link-add-button").click();
    const link = page.locator("#links tbody tr");
    await expect(link).toHaveCount(1);
    await expect(link.locator(".txid")).toHaveText(`${"ab".repeat(32)}:0`);
    await expect(link.locator("td").nth(1)).toHaveText("0.00050000");
    await expect(link.locator("td").nth(2)).toHaveText("user");
    await expect(page.locator("#link-txid")).toHaveValue(""); // cleared once added
    await link.locator(".remove-link").click();
    await expect(page.locator("#links-panel")).toContainText("No links.");
    await page.locator("#links-show").click(); // still none once reopened
    await expect(page.locator("#links-panel")).toContainText("No links.");

    // A malformed number clears the open panel too.
    await page.locator("#links-event").fill("1e2");
    await page.locator("#links-show").click();
    await expect(page.locator("#tracing-error")).toHaveText("Enter the event's number, as the Events list shows it.");
    await expect(page.locator("#links-panel")).toHaveCount(0);
    await page.locator("#links-event").fill(String(buy));
    await page.locator("#links-show").click();
    await expect(page.locator("#links-panel")).toContainText("No links.");

    // Another event's number that doesn't exist: the old panel goes, so nothing can be linked to it.
    await page.locator("#links-event").fill(String(buy + 100));
    await page.locator("#links-show").click();
    await expect(page.locator("#tracing-error")).not.toHaveCount(0);
    await expect(page.locator("#links-panel")).toHaveCount(0);

    // A block-time override: a malformed txid is refused in the page, an uncached one by the app.
    await expect(page.locator("#tracing")).toContainText("No overrides.");
    await page.locator("#override-txid").fill("XYZ");
    await page.locator("#override-set").click();
    await expect(page.locator("#tracing-error")).toHaveText("A transaction id is 64 lowercase hex characters.");
    await page.locator("#override-txid").fill("cd".repeat(32));
    await page.locator("#override-set").click();
    await expect(page.locator("#tracing-error")).toHaveText("Enter the time to use for the transaction, in UTC.");
    await page.locator("#override-at").fill("2025-01-02T10:00");
    await page.locator("#override-set").click();
    await expect(page.locator("#tracing-error")).toContainText("sync first");
    await expect(page.locator("#block-times")).toHaveCount(0);

    // A cached, confirmed transaction takes an override within two hours of its block's time, which
    // is listed and then withdrawn. The miner's address, imported and scanned, has one; opening it in
    // the graph caches it.
    await page.locator("#kind-addresses").check();
    await page.locator("#import-text").fill(MINED_TO);
    await page.locator("#preview-button").click();
    await page.locator("#import-button").click();
    await expect(page.locator("#import-result")).toContainText("Imported 1 new address.");
    const mined = page.locator("#holdings-addresses tbody tr", { hasText: MINED_TO });
    await expect(async () => {
      await page.locator("#holdings-refresh").click();
      await expect(mined.locator(".scan")).toHaveText("scanned", { timeout: 2_000 });
    }).toPass({ timeout: 60_000 });
    const outpoint = (await page.locator("#holdings-utxos .txid").first().textContent())?.trim() ?? "";
    const [txid] = outpoint.split(":");
    expect(txid).toMatch(/^[0-9a-f]{64}$/);
    await page.locator("#graph-txid").fill(txid);
    const [opened] = await Promise.all([
      page.waitForResponse((r) => r.url().endsWith("/api/graph/tx") && r.request().method() === "POST"),
      page.locator("#graph-open").click(),
    ]);
    await expect(page.locator("#graph-panel-txid")).toHaveText(txid);
    // The override's time comes from the cached block's own time (one minute later, to the minute), never the wall clock.
    const blockTime = ((await opened.json()) as { block_time: number | null }).block_time;
    expect(typeof blockTime).toBe("number");
    await page.locator("#override-txid").fill(txid);
    const minute = new Date(((blockTime ?? 0) + 60) * 1000).toISOString().slice(0, 16); // `fill` takes no seconds
    await page.locator("#override-at").fill(minute);
    await page.locator("#override-set").click();
    const override = page.locator("#block-times tbody tr");
    await expect(override).toHaveCount(1);
    await expect(override.locator(".txid")).toHaveText(txid);
    await expect(override.locator("td").nth(1)).toHaveText(new RegExp(`^${minute}:00(\\+00:00|Z)$`)); // stored as entered, in UTC
    // #479: the cached block's own time beside it, and it applies (no stale notice)
    await expect(override.locator(".override-block-time")).toHaveText(new Date((blockTime ?? 0) * 1000).toISOString().replace(".000Z", "+00:00"));
    await expect(override.locator(".override-stale")).toHaveCount(0);
    await expect(page.locator("#tracing-error")).toHaveCount(0);
    // #479: an override that no longer applies says why. A regtest reorg isn't scripted, so the listing's
    // reply is rewritten as the server gives a moved one (another block's copy, more than one: no time);
    // a real replacement (a minute later) makes the view list it again.
    let reason = "moved";
    await page.route("**/api/block-times", async (route) => {
      if (route.request().method() !== "GET") return route.continue();
      const real = await route.fetch();
      const body = (await real.json()) as { block_times: Record<string, unknown>[] };
      for (const b of body.block_times) Object.assign(b, { block_time: null, applies: false, not_applying: reason });
      await route.fulfill({ response: real, json: body });
    });
    await page.locator("#override-txid").fill(txid); // a set clears both fields
    await page.locator("#override-at").fill(new Date(((blockTime ?? 0) + 120) * 1000).toISOString().slice(0, 16));
    await page.locator("#override-set").click();
    await expect(page.locator("#tracing-error")).toHaveCount(0);
    await expect(override.locator(".override-stale")).toContainText("now in another block");
    await expect(override.locator(".override-stale")).toContainText("A report that uses it is blocked");
    await expect(override.locator(".override-block-time")).toHaveText("—");
    // a reason the screen doesn't know, even one named like an inherited property, still says something
    reason = "constructor";
    await page.locator("#override-txid").fill(txid);
    await page.locator("#override-at").fill(new Date(((blockTime ?? 0) + 180) * 1000).toISOString().slice(0, 16));
    await page.locator("#override-set").click();
    await expect(page.locator("#tracing-error")).toHaveCount(0);
    await expect(override.locator(".override-stale")).toHaveText(/^\s*Not applied: reload\.$/);
    await page.unroute("**/api/block-times");
    await override.locator(".withdraw-override").click();
    await expect(page.locator("#block-times")).toHaveCount(0);
    await expect(page.locator("#tracing")).toContainText("No overrides.");

    // T-105: every input still in the view (the link fields were checked above, while open) has
    // autocomplete and spellcheck off, and no URL carried a txid.
    const fields = await page
      .locator("#tracing input")
      .evaluateAll((inputs) =>
        inputs.map((i) => `${i.id || i.getAttribute("aria-label")}:${i.getAttribute("autocomplete")}:${i.getAttribute("spellcheck")}`),
      );
    for (const f of fields) expect(f, f).toMatch(/:off:false$/);
    expect(urls.filter((u) => u.includes("/api/") && /[0-9a-f]{64}/i.test(u))).toEqual([]);
    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
