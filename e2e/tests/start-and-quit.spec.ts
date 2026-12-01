// The first user flow (M0.3): start the app against a regtest node, open the launch file as the
// browser would, see the node's status, and quit. Any CSP violation fails the test (ENGINEERING §3.1), and
// so does anything the network guard logged, the in-app Quit's shutdown included (#494).
import { pathToFileURL } from "node:url";

import { expect, test } from "@playwright/test";

import { startApp, stop } from "./app";

test("the app starts online, shows the node's status and quits cleanly", async ({ page }) => {
  const violations: string[] = [];
  await page.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", (e) => {
      (window as unknown as { __csp: string[] }).__csp ??= [];
      (window as unknown as { __csp: string[] }).__csp.push(`${e.violatedDirective} ${e.blockedURI}`);
    });
  });
  page.on("console", (msg) => {
    if (msg.type() === "error" && /Content Security Policy/i.test(msg.text())) violations.push(msg.text());
  });

  // The placeholder page shows the same texts, so only these prove the production build is served.
  const scripts: string[] = [];
  page.on("response", (response) => {
    if (response.request().resourceType() === "script") scripts.push(`${response.status()} ${new URL(response.url()).pathname}`);
  });

  const app = await startApp();
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page).toHaveURL(`http://127.0.0.1:${app.port}/`); // the token is gone from the address (T-110)
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");
    expect(await page.evaluate(() => window.sessionStorage.getItem("session"))).toBeTruthy();
    await expect(page.locator("#root > main")).toBeVisible(); // React rendered into the build's root
    expect(scripts.length).toBeGreaterThan(0);
    for (const script of scripts) expect(script).toMatch(/^200 \/assets\/[^/]+\.js$/); // Vite's hashed bundle
    expect(await page.evaluate(() => (window as unknown as { __csp?: string[] }).__csp ?? [])).toEqual([]);

    const exited = new Promise<number | null>((done) => app.proc.once("exit", done));
    await page.locator("#quit").click();
    await expect(page.locator("#status")).toHaveText("Coin Accounting has stopped. You can close this tab.");
    expect(await exited).toBe(0);
  } finally {
    await stop(app); // after Quit: checks the network guard's log, shutdown included (#494), and removes the workdir
  }
  expect(violations).toEqual([]);
});
