// The tab bar (#655): one tab per view, only the open tab's view shown, every view kept mounted so what
// the user typed survives a switch, arrow keys move between tabs, and the open tab survives a reload
// without touching the URL (its hash is the launch token's alone, T-110). The production build under the
// real CSP. Synthetic regtest data only.
import { pathToFileURL } from "node:url";

import { expect, test } from "@playwright/test";

import { openTab, startApp, stop, watchCsp } from "./app";

const TABS = ["Holdings", "Import", "Events", "Graph", "Coin tracing", "Sell planner", "Reports", "Prices"];
const VIEWS = ["#holdings", "#preview-button", "#events", "#graph-view", "#tracing", "#sell-planner", "#reports", "#prices"];

test("the views are tabs: one shown at a time, each kept mounted, the open tab remembered", async ({ page }) => {
  const violations = await watchCsp(page);
  const app = await startApp();
  try {
    await page.goto(pathToFileURL(app.launchFile).href);
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");
    const tabs = page.getByRole("tab");
    await expect(tabs).toHaveText(TABS);
    await expect(page.getByRole("tablist")).toHaveAttribute("aria-label", "Views");

    // Holdings opens first; every view is in the page, but only the open tab's panel is shown.
    const shown = async (open: string) => {
      for (const [i, name] of TABS.entries()) {
        const tab = page.getByRole("tab", { name, exact: true });
        const panel = page.locator(`#${await tab.getAttribute("aria-controls")}`);
        await expect(panel).toHaveAttribute("role", "tabpanel");
        await expect(panel.locator(VIEWS[i]).first()).toHaveCount(1); // mounted, shown or not
        if (name === open) {
          await expect(tab).toHaveAttribute("aria-selected", "true");
          await expect(tab).toHaveAttribute("tabindex", "0");
          await expect(panel).toBeVisible();
        } else {
          await expect(tab).toHaveAttribute("aria-selected", "false");
          await expect(tab).toHaveAttribute("tabindex", "-1");
          await expect(panel).toBeHidden();
        }
      }
    };
    await shown("Holdings");

    // Clicking a tab shows its view; what was typed in another view is still there when it comes back.
    await openTab(page, "Events");
    await shown("Events");
    await page.locator("#event-note").fill("kept across tabs");
    await openTab(page, "Reports");
    await shown("Reports");
    await openTab(page, "Events");
    await expect(page.locator("#event-note")).toHaveValue("kept across tabs");

    // The arrow keys move between tabs, wrapping at both ends, and move the focus with them.
    await page.getByRole("tab", { name: "Events" }).focus();
    await page.keyboard.press("ArrowRight");
    await shown("Graph");
    await expect(page.getByRole("tab", { name: "Graph" })).toBeFocused();
    // The graph was created while its tab was hidden (0x0): once shown, its canvas takes the panel's size.
    await expect
      .poll(() => page.locator("#graph canvas").first().evaluate((c) => (c as HTMLCanvasElement).width))
      .toBeGreaterThan(0);
    await openTab(page, "Holdings");
    await page.getByRole("tab", { name: "Holdings" }).focus();
    await page.keyboard.press("ArrowLeft");
    await shown("Prices");
    await page.keyboard.press("ArrowRight");
    await shown("Holdings");
    // Home and End go to the first and the last tab.
    await page.keyboard.press("End");
    await shown("Prices");
    await expect(page.getByRole("tab", { name: "Prices" })).toBeFocused();
    await page.keyboard.press("Home");
    await shown("Holdings");
    await expect(page.getByRole("tab", { name: "Holdings" })).toBeFocused();

    // A reload keeps the open tab (sessionStorage) and leaves the address without a hash (T-110).
    await openTab(page, "Coin tracing");
    await page.reload();
    await expect(page.locator("#status")).toHaveText("Connected to Bitcoin Core (regtest).");
    await shown("Coin tracing");
    await expect(page).toHaveURL(`http://127.0.0.1:${app.port}/`);
    expect(await page.evaluate(() => window.sessionStorage.getItem("tab"))).toBe("tracing");
  } finally {
    await stop(app);
  }
  expect(await violations()).toEqual([]);
});
