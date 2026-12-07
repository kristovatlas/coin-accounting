// M5's Prices view (PLAN §6, ADR 0039): the first-run choice of how to reach the price sources, a
// refresh through a SOCKS5 proxy on loopback that nothing answers (so it fails, offline, and stores
// nothing), and changing the choice to direct. It never refreshes directly, which would reach the
// internet: the network guard fails the spec on any connection off loopback (#494). The production
// build under the real CSP. No chain data is needed.
import { createServer } from "node:net";
import { pathToFileURL } from "node:url";

import { expect, test } from "@playwright/test";

import { openTab, startApp, stop, watchCsp } from "./app";

/** A loopback port nothing listens on: bound by the OS, then released. */
async function closedPort(): Promise<number> {
  const server = createServer();
  await new Promise<void>((done, fail) => {
    server.once("error", fail);
    server.listen(0, "127.0.0.1", done);
  });
  const address = server.address();
  await new Promise<void>((done) => server.close(() => done()));
  if (address === null || typeof address === "string") throw new Error("no port");
  return address.port;
}

test("the first run asks how to reach the price sources; a failed refresh stores nothing", async ({ page }) => {
  const violations = await watchCsp(page);
  const app = await startApp();
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");

    await openTab(page, "Prices");
    const prices = page.locator("#prices");
    await expect(prices.locator("#price-attribution")).toHaveText(
      "USD prices: Coin Metrics reference rate (CC BY-NC 4.0, non-commercial use). Cross-check and EUR/GBP: Bitstamp. FX: European Central Bank.",
    );
    // The first-run choice, with Tor's defaults; no refresh until the user has chosen (ADR 0039).
    await expect(prices.locator("#price-proxy-choice")).toBeVisible();
    await expect(prices.locator("#price-proxy-choice")).toContainText("never depend on your records");
    await expect(prices.locator("#price-proxy-host")).toHaveValue("127.0.0.1");
    await expect(prices.locator("#price-proxy-port")).toHaveValue("9050");
    await expect(prices.locator("#prices-refresh")).toBeDisabled();
    await expect(prices.locator("#prices-none")).toBeVisible();

    // A SOCKS5 proxy on a loopback port nothing listens on.
    const port = await closedPort();
    await prices.locator("#price-proxy-socks5").check();
    await prices.locator("#price-proxy-port").fill(String(port));
    await prices.locator("#price-proxy-save").click();
    await expect(prices.locator("#price-proxy")).toContainText(`Through the SOCKS5 proxy at 127.0.0.1:${port}`);
    await expect(prices.locator("#price-proxy-choice")).toHaveCount(0);

    // Refresh: the job fails at the proxy, with its fixed message, and nothing is stored (T-304).
    await expect(prices.locator("#prices-refresh")).toBeEnabled();
    await prices.locator("#prices-refresh").click();
    const job = prices.locator("#price-refresh-job");
    // The view polls the job's own route (GET /api/jobs/<id>, architecture §3) until it ends.
    await expect(job).toHaveAttribute("data-state", "failed", { timeout: 60_000 });
    await expect(job).toContainText("A price source couldn't be used: www.bitstamp.net:");
    await expect(job).toContainText("Nothing was stored, and the cached prices are unchanged");
    await expect(job).not.toContainText(String(port)); // the message never repeats the setting
    await expect(prices.locator("#prices-none")).toBeVisible();
    await expect(prices.locator("#prices-refresh")).toBeEnabled(); // it can be tried again
    await expect(prices.locator("#price-refresh-wait")).toHaveCount(0); // polling has stopped
    await expect(prices.locator("#price-proxy-running-note")).toHaveCount(0); // the choice wasn't changed

    // A refresh names the choice the view shows, and runs only on that route (T-302). A view whose choice
    // another window changed is stood in for by naming another closed port: the app refuses it with a
    // fixed message, starts no job, and the view reloads the choice.
    const refreshRoute = "**/api/prices/refresh";
    const other = port === 65535 ? port - 1 : port + 1;
    await page.route(refreshRoute, (route) =>
      route.continue({ postData: JSON.stringify({ proxy: { mode: "socks5", host: "127.0.0.1", port: other } }) }),
    );
    await prices.locator("#prices-refresh").click();
    await expect(prices.locator("#prices-error")).toHaveText(
      "The way to reach the price sources changed in another window: reload and check it before refreshing",
    );
    await expect(job).toHaveAttribute("data-state", "failed"); // still the earlier job: none was started
    await expect(prices.locator("#price-proxy")).toContainText(`Through the SOCKS5 proxy at 127.0.0.1:${port}`);
    await page.unroute(refreshRoute);

    // Change the choice to direct, and see it saved (but don't refresh: that would reach the internet).
    await prices.locator("#price-proxy-change").click();
    await expect(prices.locator("#prices-refresh")).toBeDisabled(); // not with an unsaved choice on screen
    await prices.locator("#price-proxy-direct").check();
    await prices.locator("#price-proxy-save").click();
    await expect(prices.locator("#price-proxy")).toContainText("Directly: the price sources see your IP address.");
    await page.reload();
    await expect(page.locator("#prices #price-proxy")).toContainText("Directly");
    await expect(page.locator("#prices #prices-none")).toBeVisible();
    // On load, the view shows the latest refresh job this run from the status route, already ended.
    await expect(page.locator("#prices #price-refresh-job")).toHaveAttribute("data-state", "failed");
    await expect(page.locator("#prices #price-refresh-wait")).toHaveCount(0);

    expect(await violations()).toEqual([]);
  } finally {
    await stop(app); // fails the spec on any connection off loopback the refresh made (#494)
  }
});
