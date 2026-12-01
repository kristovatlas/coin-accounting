// M6's events (PLAN §2, §7): enter a purchase, a gift and a spend by hand (a spend with its txid and
// valuation source, #319), see refusals before anything is sent, and choose a spend's lots in a custodial
// account whose lots are chosen by hand (ADR 0021 §1). A self-custody wallet offers no picker: its lots
// follow the coins it spends (ADR 0041 §2).
// The production build under the real CSP. Synthetic data only.
import { pathToFileURL } from "node:url";

import { expect, type Page, test } from "@playwright/test";

import { startApp, stop, watchCsp } from "./app";

/** Each stored event's kind, txid and valuation source, in id order, read through the API. */
async function storedFields(page: Page): Promise<[string, string | null, string | null][]> {
  return page.evaluate(async () => {
    const response = await fetch("/api/events", {
      headers: { Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}` },
    });
    type Stored = { id: number; kind: string; txid: string | null; valuation_source: string | null };
    const { events } = (await response.json()) as { events: Stored[] };
    return events
      .sort((a, b) => a.id - b.id)
      .map((e) => [e.kind, e.txid, e.valuation_source] as [string, string | null, string | null]);
  });
}

test("events are entered, refused when malformed, a lot is chosen, and a chosen lot's purchase is kept", async ({
  page,
}) => {
  const violations = await watchCsp(page);
  const app = await startApp();
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");

    await page.locator("#new-wallet-name").fill("Cold wallet");
    await expect(page.locator("#new-wallet-manual")).toHaveCount(0); // a wallet's lots follow its coins
    await page.locator("#new-wallet").click();
    await expect(page.locator("#import-account option")).toHaveText(["Cold wallet"]); // created
    // The UI has no form for custodial accounts yet (#319): make one whose lots are chosen by hand
    // through the API, with the page's own session (same origin, under the CSP).
    const created = await page.evaluate(async () => {
      const post = async (path: string, body: object) => {
        const response = await fetch(path, {
          method: "POST",
          headers: {
            Authorization: `Bearer ${window.sessionStorage.getItem("session") ?? ""}`,
            "Content-Type": "application/json",
          },
          body: JSON.stringify(body),
        });
        return { status: response.status, body: (await response.json()) as { id?: number } };
      };
      const exchange = await post("/api/entities", { name: "An exchange", kind: "exchange" });
      const broker = await post("/api/tax-accounts", {
        name: "Broker",
        kind: "custodial",
        entity_id: exchange.body.id,
        automatic: false,
      });
      const wallet = await post("/api/tax-accounts", { name: "Hand-picked", kind: "self_custody", automatic: false });
      return [exchange.status, broker.status, wallet.status];
    });
    expect(created).toEqual([201, 201, 422]); // and a hand-picked self-custody wallet is refused
    await page.locator("#events-refresh").click();
    await expect(page.locator("#event-account option")).toHaveText(["Account…", "Cold wallet", "Broker"]);

    const rows = page.locator("#events-list tbody tr");

    // A self-custody wallet's spend offers no lot picker.
    await page.locator("#event-kind").selectOption("buy");
    await page.locator("#event-account").selectOption({ label: "Cold wallet" });
    await page.locator("#event-at").fill("2025-01-02T09:00");
    await page.locator("#event-btc").fill("0.001");
    await page.locator("#event-usd").fill("50.00");
    await page.locator("#event-add").click();
    await expect(rows).toHaveCount(1);
    await page.locator("#event-kind").selectOption("spend");
    await page.locator("#event-at").fill("2025-03-01T09:00");
    await page.locator("#event-btc").fill("0.0004");
    await page.locator("#event-usd").fill("30.00");
    // the on-chain transaction it was (#319): refused unless it is a txid, stored in lower case
    await page.locator("#event-txid").fill("abc");
    await page.locator("#event-add").click();
    await expect(page.locator("#events-error")).toHaveText("A transaction id is 64 hex characters.");
    await expect(rows).toHaveCount(1);
    // the form's own check, not only the API's: 64 characters with one that isn't hex (last or first), and 63
    // or 65 hex ones (#515). Before each, a good txid with an over-long source shows another refusal, so each
    // is seen afresh.
    for (const bad of [`${"ab".repeat(31)}ag`, `g${"a".repeat(63)}`, "a".repeat(63), "a".repeat(65)]) {
      await page.locator("#event-txid").fill("ef".repeat(32)); // synthetic
      await page.locator("#event-valuation-source").fill("x".repeat(201));
      await page.locator("#event-add").click();
      await expect(page.locator("#events-error")).toHaveText("Keep the valuation source to 200 characters or fewer.");
      await page.locator("#event-txid").fill(bad);
      await page.locator("#event-add").click();
      await expect(page.locator("#events-error"), bad).toHaveText("A transaction id is 64 hex characters.");
      await expect(rows).toHaveCount(1);
    }
    const spendTxid = "ab".repeat(32); // synthetic
    await page.locator("#event-txid").fill(`  ${spendTxid.toUpperCase()} `); // trimmed, too
    // the API's limit is 200 characters: 201 is refused before anything is sent
    await page.locator("#event-valuation-source").fill("x".repeat(201));
    await page.locator("#event-add").click();
    await expect(page.locator("#events-error")).toHaveText("Keep the valuation source to 200 characters or fewer.");
    await expect(rows).toHaveCount(1);
    // counted in characters, as the API counts them: 200 outside the BMP (400 UTF-16 units) are taken
    const astral = "\u{1D7D9}".repeat(200);
    await page.locator("#event-valuation-source").fill(astral);
    await page.locator("#event-add").click();
    await expect(rows).toHaveCount(2);
    await expect(rows.filter({ hasText: "Spend" }).locator(".txid")).toHaveText(spendTxid);
    // both are cleared for the next event
    await expect(page.locator("#event-txid")).toHaveValue("");
    await expect(page.locator("#event-valuation-source")).toHaveValue("");
    // a source typed for a kind with a USD amount isn't sent, or checked, with one that has none (a gift
    // given): even one over the limit
    await page.locator("#event-valuation-source").fill("y".repeat(201));
    await page.locator("#event-kind").selectOption("gift_out");
    await expect(page.locator("#event-valuation-source")).toHaveCount(0);
    await page.locator("#event-at").fill("2025-03-02T09:00");
    await page.locator("#event-btc").fill("0.0001");
    // a leaving event with no USD amount still names its transaction (ADR 0041; #515)
    const giftTxid = "cd".repeat(32); // synthetic
    await page.locator("#event-txid").fill(giftTxid);
    await page.locator("#event-add").click();
    await expect(rows).toHaveCount(3);
    expect(await storedFields(page)).toEqual([
      ["buy", null, null],
      ["spend", spendTxid, astral],
      ["gift_out", giftTxid, null],
    ]);
    await expect(rows.filter({ hasText: "Gift given" }).locator(".txid")).toHaveText(giftTxid);
    await expect(rows.filter({ hasText: "Spend" }).locator(".choose")).toHaveCount(0);
    for (const kind of ["Gift given", "Spend", "Buy (exchange)"]) {
      await rows.filter({ hasText: kind }).locator(".remove").click();
    }
    await expect(rows).toHaveCount(0);

    await page.locator("#event-kind").selectOption("buy");
    await page.locator("#event-account").selectOption({ label: "Broker" });
    await page.locator("#event-at").fill("2025-01-02T10:00");
    await page.locator("#event-btc").fill("0.001");
    await page.locator("#event-usd").fill("50.00");
    await page.locator("#event-add").click();
    await expect(rows).toHaveCount(1);
    await expect(rows.first().locator(".btc")).toHaveText("0.00100000");
    // its lot is named by its event's id, which isn't 1: the wallet's removed events used ids up (AUTOINCREMENT)
    const buy = (await rows.first().locator(".id").textContent()) ?? "";
    expect(buy).not.toBe("1");

    await page.locator("#event-kind").selectOption("spend");
    await page.locator("#event-at").fill("2025-03-01T10:00");
    await page.locator("#event-btc").fill("0.0004");
    await page.locator("#event-usd").fill("30.00");
    await page.locator("#event-add").click();
    await expect(rows).toHaveCount(2);

    // A gift received keeps the donor's basis, the FMV and the donor's date.
    await page.locator("#event-kind").selectOption("gift_in");
    await page.locator("#event-at").fill("2025-02-01T10:00");
    await page.locator("#event-btc").fill("0.0002");
    await page.locator("#event-usd").fill("12.00");
    await page.locator("#event-fmv").fill("20.00");
    await page.locator("#event-donor-date").fill("2020-05-01");
    await page.locator("#event-add").click();
    await expect(rows).toHaveCount(3);
    await expect(rows.filter({ hasText: "Gift received" }).locator(".usd")).toHaveText("12.00");

    // USD text the API can't take is refused before anything is sent.
    await page.locator("#event-kind").selectOption("spend");
    await page.locator("#event-btc").fill("0.0001");
    await page.locator("#event-usd").fill("$1,000");
    await page.locator("#event-add").click();
    await expect(page.locator("#events-error")).toHaveText("Enter USD amounts such as 1250.50, without $ or commas.");
    await page.locator("#event-usd").fill("30.00");

    // An amount that isn't BTC is refused before anything is sent.
    await page.locator("#event-btc").fill("1e-3");
    await page.locator("#event-add").click();
    await expect(page.locator("#events-error")).toHaveText("Enter BTC amounts such as 0.015.");
    await expect(rows).toHaveCount(3);

    // The account's lots are chosen by hand, so its spend offers the picker.
    const spend = rows.filter({ hasText: "Spend" });
    await spend.locator(".choose").click();
    await expect(page.locator("#choose-lots-save")).toBeDisabled(); // nothing chosen, nothing changed
    await page.locator("#choose-lots-text").fill(`${buy} 0.0004`);
    await page.locator("#choose-lots-save").click();
    await expect(spend.locator(".choices")).toContainText(`${buy} 0.00040000 (chosen `);

    // Reopened, the panel shows the saved choice; the same lots typed another way aren't offered for saving
    // again, which would re-date the choice (ADR 0008 §3).
    await spend.locator(".choose").click();
    await expect(page.locator("#choose-lots-text")).toHaveValue(`${buy} 0.00040000`);
    await page.locator("#choose-lots-text").fill(`${buy}   0.0004`);
    await expect(page.locator("#choose-lots-save")).toBeDisabled();
    await page.locator("#choose-lots-cancel").click();
    await expect(page.locator("#choose-lots")).toHaveCount(0);

    // The purchase the choice names is kept until the choice changes.
    await rows.filter({ hasText: "Buy (exchange)" }).locator(".remove").click();
    await expect(page.locator("#events-error")).toHaveText(
      "other events' choices name this event's lots: change them first",
    );
    await expect(rows).toHaveCount(3);
    await spend.locator(".remove").click();
    await expect(rows).toHaveCount(2);
    // no later event inherited a txid or a source
    expect((await storedFields(page)).filter(([, txid, source]) => txid !== null || source !== null)).toEqual([]);
    expect(await violations()).toEqual([]);
  } finally {
    await stop(app);
  }
});
