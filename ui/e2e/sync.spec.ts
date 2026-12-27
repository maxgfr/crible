/**
 * The saved presets on a storage of the user's own (localkeep, on a GitHub repository in memory). What must hold: nothing
 * is lost, nothing is asked of the network while it is off, and nothing readable leaves the device.
 */
import { type Browser, type BrowserContext, expect, type Page, test } from "@playwright/test";
import { readFileSync } from "node:fs";
import {
  connectGithub,
  copySetupCode,
  enterSetupCode,
  eraseBrowserData,
  expectConnected,
  type FakeGithub,
  fakeGithub,
  panel,
  requestsOutside,
  serveGithub,
  syncNow,
} from "./fake-github";

const KEY = "crible.custom-presets";
/** What the version before this one stored, written by its own build. */
const BEFORE = JSON.parse(readFileSync(new URL("fixtures/storage-before-sync.json", import.meta.url), "utf8")) as Record<string, string>;
const FILE = "localkeep/crible.lk";
const NAMES = ["Cash cows", "P/E < 12", "P/E > 12", "価値株"];

interface Saved {
  id: string;
  name: string;
  dsl: string;
}

/** The API of a small dataset. */
const serveApi = (context: BrowserContext) =>
  context.route("**/api/**", (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/api/screen")
      return route.fulfill({
        json: { rows: [{ symbol: "AIR.PA", name: "Airbus", country: "FR", piotroski_f: 8 }], total: 1, page: 1, tookMs: 3, listings: "main" },
      });
    if (pathname === "/api/presets")
      return route.fulfill({ json: [{ id: "piotroski-strong", name: "Piotroski strong", description: "", dsl: "piotroski_f >= 7" }] });
    if (pathname === "/api/status") return route.fulfill({ json: { universe: 8, snapshot: true } });
    return route.fulfill({ status: 404, json: {} });
  });

let github: FakeGithub;
async function prepare(context: BrowserContext) {
  await serveApi(context);
  await serveGithub(context, github);
  await context.clock.install();
}
test.beforeEach(async ({ context }) => {
  github = fakeGithub();
  await prepare(context);
});

async function open(page: Page) {
  await page.goto("/");
  await expect(page.getByText("AIR.PA").first()).toBeVisible();
}
/** The app with these presets, by default what the version before had. */
async function openWith(page: Page, presets = BEFORE[KEY]!) {
  // not from the app itself, which would write its own
  await page.goto("/icon.svg");
  await page.evaluate((data) => Object.entries(data).forEach(([key, value]) => localStorage.setItem(key, value)), { ...BEFORE, [KEY]: presets });
  await open(page);
}
const text = (page: Page) => page.evaluate((key) => localStorage.getItem(key)!, KEY);
const saved = async (page: Page): Promise<Saved[]> => JSON.parse(await text(page));
const names = async (page: Page) => (await saved(page)).map((p) => p?.name).sort();

const trigger = (page: Page) => page.getByRole("button", { name: /^Presets?\b/ });
const newName = (page: Page) => page.getByLabel("New preset name");
async function openMenu(page: Page) {
  if (!(await newName(page).isVisible())) await trigger(page).click();
}
/** Runs a filter and saves it. */
async function save(page: Page, name: string, dsl: string) {
  await closePanel(page);
  await page.getByLabel("DSL query").fill(dsl);
  await page.getByLabel("DSL query").press("Enter");
  await openMenu(page);
  await newName(page).fill(name);
  await page.getByRole("button", { name: /^(Save|Replace)$/ }).click();
  await expect.poll(async () => (await saved(page)).find((p) => p?.name === name)?.dsl).toBe(dsl);
}
async function remove(page: Page, name: string) {
  await closePanel(page);
  await openMenu(page);
  await page.getByRole("button", { name: `Delete preset ${name}` }).click();
}

async function openPanel(page: Page) {
  if (await panel(page).isVisible()) return;
  await openMenu(page);
  await page.getByRole("button", { name: "Your own storage…" }).click();
  await expect(panel(page)).toBeVisible();
}
async function closePanel(page: Page) {
  if (await panel(page).isVisible()) await page.getByRole("button", { name: "Close" }).click();
}
async function sync(page: Page) {
  await openPanel(page);
  await syncNow(page);
  await expect(panel(page).getByRole("alert")).toBeEmpty();
}
async function connect(page: Page) {
  await openPanel(page);
  await connectGithub(page);
  await expectConnected(page);
}
/** Another browser that reaches the same storage, with what `page` has. */
async function secondDevice(browser: Browser, page: Page, presets?: string) {
  const { baseURL, viewport } = test.info().project.use;
  const context = await browser.newContext({ baseURL: baseURL!, viewport: viewport! });
  await prepare(context);
  const phone = await context.newPage();
  await (presets ? openWith(phone, presets) : open(phone));
  await openPanel(phone);
  await openPanel(page);
  await enterSetupCode(phone, await copySetupCode(page));
  await expectConnected(phone);
  return phone;
}
/** What another device did comes by itself, coming back to the page. */
async function comeBack(page: Page) {
  const { length } = github.calls;
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  // It leaves a minute between two syncs that nobody asked for.
  await expect
    .poll(async () => {
      if (github.calls.length === length) await page.clock.runFor(10_000);
      return github.calls.length;
    })
    .toBeGreaterThan(length);
}

test("off, nothing is asked of the network nor loaded, the menu included", async ({ page, context, baseURL }) => {
  const outside = requestsOutside(context, baseURL!);
  const files: string[] = [];
  context.on("request", (request) => ["script", "stylesheet"].includes(request.resourceType()) && files.push(request.url()));
  await openWith(page);
  await save(page, "Cash cows", "fcf_margin >= 0.1");
  await expect(page.getByRole("button", { name: "Your own storage…" })).toBeVisible();
  expect(new Set(files).size).toBe(2);
  expect(await page.evaluate(() => indexedDB.databases())).toEqual([]);
  expect(await page.evaluate(() => Object.keys(localStorage).sort())).toEqual(Object.keys(BEFORE).sort());

  await openPanel(page);
  await expect(panel(page).getByText(/^Off\./)).toBeVisible();
  expect(outside).toEqual([]);
});

test("what the version before stored opens, and stays as it was", async ({ page }) => {
  await openWith(page);
  await openMenu(page);
  const custom = page.getByRole("group", { name: "Custom" });
  for (const { name, dsl } of JSON.parse(BEFORE[KEY]!) as Saved[]) {
    await expect(custom.getByText(name, { exact: true })).toBeVisible();
    await expect(custom.getByText(dsl, { exact: true })).toBeVisible();
  }
  await custom.getByText("Cash cows").click();
  await expect(trigger(page)).toHaveText("Preset: Cash cows");
  await page.reload();
  await expect(page.getByText("AIR.PA").first()).toBeVisible();
  expect(await text(page)).toBe(BEFORE[KEY]);
});

test("erased with the browser's data, everything comes back with the setup code", async ({ page }) => {
  await openWith(page);
  await connect(page);
  const code = await copySetupCode(page);
  expect(github.files.get(FILE)!.bytes.toString("latin1")).not.toMatch(/Cash|fcf_margin|piotroski/);

  await page.goto("/icon.svg");
  await eraseBrowserData(page);
  await open(page);
  await openPanel(page);
  await enterSetupCode(page, code);
  await expectConnected(page);
  const byId = (a: Saved, b: Saved) => (a.id < b.id ? -1 : 1);
  expect((await saved(page)).sort(byId)).toEqual((JSON.parse(BEFORE[KEY]!) as Saved[]).sort(byId));

  // After a reload it goes on by itself, the panel closed.
  await page.reload();
  const { sha } = github.files.get(FILE)!;
  await save(page, "Cheap", "peg_ratio <= 1");
  await page.clock.runFor(60_000);
  await expect.poll(() => github.files.get(FILE)!.sha).not.toBe(sha);
});

test("two devices get what the other saved, replaced and deleted", async ({ page, browser }) => {
  await openWith(page);
  await connect(page);
  const phone = await secondDevice(browser, page);
  await save(page, "Cheap", "peg_ratio <= 1");
  await save(page, "Cash cows", "fcf_margin >= 0.1");
  await remove(phone, "P/E < 12");
  await save(phone, "Solid", "altman_z > 3");
  await sync(page);
  await sync(phone);
  await sync(page);
  for (const device of [page, phone]) {
    expect(await names(device)).toEqual(["Cash cows", "Cheap", "P/E > 12", "Solid", "価値株"]);
    expect((await saved(device)).find((p) => p.name === "Cash cows")!.dsl).toBe("fcf_margin >= 0.1");
  }

  // The preset on screen is deleted elsewhere: its filter stays, without its name.
  await closePanel(page);
  await openMenu(page);
  await page.getByText("Solid", { exact: true }).click();
  await expect(trigger(page)).toHaveText("Preset: Solid");
  await remove(phone, "Solid");
  await sync(phone);
  await comeBack(page);
  await expect(trigger(page)).toHaveText("Presets");
  await expect(page.getByLabel("DSL query")).toHaveValue("altman_z > 3");
  await phone.context().close();
});

test("a preset changed on both devices shows one version, and the panel holds the other", async ({ page, browser }) => {
  await openWith(page);
  await connect(page);
  const phone = await secondDevice(browser, page);
  await save(page, "Cash cows", "fcf_margin >= 0.1");
  await save(phone, "Cash cows", "fcf_margin >= 0.2");
  await sync(page);
  await sync(phone);
  await sync(page);
  const shown: string[] = [];
  for (const device of [page, phone]) {
    await expect(panel(device).getByText("One version shows in crible; here is the other.")).toBeVisible();
    const found = (await saved(device)).filter((p) => p.name === "Cash cows");
    expect(found).toHaveLength(1);
    shown.push(found[0]!.dsl);
  }
  expect(shown[0]).toBe(shown[1]);
  await phone.context().close();
});

test("two names that give one id both stay", async ({ page, browser }) => {
  const one = (name: string, dsl: string) => JSON.stringify([{ id: "custom-p-e-12", name, description: "custom preset", dsl }]);
  await openWith(page, one("P/E < 12", "price_to_earnings_ratio < 12"));
  await connect(page);
  const phone = await secondDevice(browser, page, one("P/E > 12", "price_to_earnings_ratio > 12"));
  await sync(phone);
  await sync(page);
  await sync(phone);
  for (const device of [page, phone]) {
    const both = await saved(device);
    expect(both.map((p) => `${p.name}: ${p.dsl}`).sort()).toEqual([
      "P/E < 12: price_to_earnings_ratio < 12",
      "P/E > 12: price_to_earnings_ratio > 12",
    ]);
    expect(new Set(both.map((p) => p.id)).size).toBe(2);
    await expect(panel(device).getByText("here is the other")).toBeHidden();
  }
  await phone.context().close();
});

test("what is being typed stays: a name while presets come, the storage when its panel closes", async ({ page, browser }) => {
  await openWith(page);
  await openPanel(page);
  await panel(page).getByLabel("Private repository").fill("me/da");
  await page.keyboard.press("Escape");
  await expect(panel(page)).toBeHidden();
  await expect(trigger(page)).toBeFocused();
  await openPanel(page);
  await expect(panel(page).getByLabel("Private repository")).toHaveValue("me/da");

  await connect(page);
  const phone = await secondDevice(browser, page);
  await closePanel(page);
  await openMenu(page);
  await newName(page).fill("Che");
  await save(phone, "Cheap", "peg_ratio <= 1");
  await sync(phone);
  await comeBack(page);
  await expect(page.getByRole("group", { name: "Custom" }).getByText("Cheap")).toBeVisible();
  await expect(newName(page)).toHaveValue("Che");
  await expect(newName(page)).toBeFocused();
  await newName(page).pressSequentially("ap");
  await expect(page.getByRole("button", { name: "Replace" })).toBeVisible();
  await phone.context().close();
});

for (const [what, damaged] of [
  ["all of it", "{damaged"],
  ["one that lost its id", JSON.stringify([...JSON.parse(BEFORE[KEY]!).slice(1), { name: "Cash cows", dsl: "fcf_margin >= 0.05" }])],
] as const)
  test(`presets that got damaged (${what}) come back, and delete nothing elsewhere`, async ({ page, browser }) => {
    await openWith(page);
    await connect(page);
    const phone = await secondDevice(browser, page);
    await openWith(page, damaged);
    await save(page, "New here", "altman_z > 3");
    await sync(page);
    await expect.poll(async () => new Set(await names(page))).toEqual(new Set([...NAMES, "New here"]));
    await sync(phone);
    expect(await names(phone)).toEqual([...NAMES, "New here"].sort());

    // Over: from now on, what is deleted here is deleted.
    expect(await page.evaluate(() => localStorage.getItem("crible.custom-presets.lost"))).toBeNull();
    await remove(page, "New here");
    await sync(page);
    await sync(phone);
    expect(await names(phone)).toEqual(NAMES);
    await phone.context().close();
  });

test("a preset that cannot be read is left alone and counted, and unreadable presets send nothing", async ({ page, browser }) => {
  await openWith(page);
  await connect(page);
  const phone = await secondDevice(browser, page);
  const damaged = JSON.parse(BEFORE[KEY]!);
  damaged[0].dsl = 3;
  await openWith(page, JSON.stringify(damaged));
  await save(page, "New here", "altman_z > 3");
  await sync(page);
  await expect(page.getByText("One saved entry of this device cannot be read")).toBeVisible();
  expect((await saved(page))[0]).toEqual(damaged[0]);
  await sync(phone);
  expect(await names(phone)).toEqual([...NAMES, "New here"].sort());

  const { sha } = github.files.get(FILE)!;
  await openWith(page, "{damaged");
  await openPanel(page);
  await syncNow(page);
  await expect(panel(page).getByRole("alert")).not.toBeEmpty();
  expect(github.files.get(FILE)!.sha).toBe(sha);
  expect(await text(page)).toBe("{damaged");
  await phone.context().close();
});

test("two tabs, one of them open since before the setup, send what each one changes", async ({ page, context, browser }) => {
  await openWith(page);
  const other = await context.newPage();
  await open(other);
  await connect(page);
  await save(other, "Cheap", "peg_ratio <= 1");
  await other.clock.runFor(60_000);
  await sync(page);
  const phone = await secondDevice(browser, page);
  expect(await names(phone)).toContain("Cheap");

  // And a sync of one tab shows in the other.
  await save(phone, "Solid", "altman_z > 3");
  await sync(phone);
  await sync(page);
  await openMenu(other);
  await expect(other.getByRole("group", { name: "Custom" }).getByText("Solid")).toBeVisible();
  await phone.context().close();
});
