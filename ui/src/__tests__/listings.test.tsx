// One row per company by default, its main listing, and the switch that shows
// every listing. A link or a saved screen from before the switch still has
// every listing, and a listing is found by its own ticker.

import { fireEvent, render, screen as rtl, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App";
import { exportCsvUrl } from "../data/api-client";
import { createStaticClient, type QueryRunner } from "../data/static-client";
import { namesListings } from "../dsl/fields";

const calls: { query: string; listings?: string }[] = [];
let exported = "";
let broken = false;

function mockApi({ hasMain = true, mainRows = 1 } = {}) {
  calls.length = 0;
  broken = false;
  const json = (body: unknown) => ({ ok: true, status: 200, json: async () => body });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url === "/api/screen") {
        const { query, listings } = JSON.parse(String(init?.body));
        calls.push({ query, ...(listings ? { listings } : {}) });
        if (broken) return { ok: false, status: 500, json: async () => ({}) };
        const main = hasMain && listings === "main";
        const all = [{ symbol: "SHEL.L" }, { symbol: "SHEL" }, { symbol: "R6C0.F" }];
        const rows = main ? all.slice(0, mainRows) : all;
        return json({ rows, total: rows.length, page: 1, tookMs: 1, listings: main ? "main" : "all" });
      }
      if (url.startsWith("/api/screen.csv")) {
        exported = url;
        return { ok: true, status: 200, headers: new Headers(), blob: async () => new Blob([]) };
      }
      if (url === "/api/presets") {
        return json([{ id: "strong", name: "Strong", description: "d", dsl: "piotroski_f >= 7" }]);
      }
      if (url === "/api/status") return json({ universe: 3, snapshot: true });
      if (url === "/api/fields") {
        return json([
          { name: "piotroski_f", type: "number" },
          ...(hasMain ? [{ name: "main_listing", type: "number" }] : []),
        ]);
      }
      return { ok: false, status: 404, json: async () => ({}) };
    }),
  );
}

const open = (hash: string) => {
  window.location.hash = hash;
  render(<App />);
};
const allListings = () => rtl.findByRole("checkbox", { name: "All listings" });
const last = () => calls[calls.length - 1];

beforeEach(() => {
  localStorage.clear();
  exported = "";
});
afterEach(() => {
  vi.unstubAllGlobals();
  window.location.hash = "#/";
});

describe("the All listings switch", () => {
  it("is off on the front page, and turns every listing on and off", async () => {
    mockApi();
    open("#/");
    expect(await allListings()).not.toBeChecked();
    expect(calls).toEqual([{ query: "", listings: "main" }]);
    expect(rtl.queryByText("R6C0.F")).not.toBeInTheDocument();
    await waitFor(() => expect(window.location.hash).toContain("listings=main"));

    fireEvent.click(await allListings());
    await waitFor(() => expect(rtl.getByText("R6C0.F")).toBeInTheDocument());
    expect(last()).toEqual({ query: "" });
    expect(window.location.hash).not.toContain("listings");

    fireEvent.click(await allListings());
    await waitFor(() => expect(last()).toEqual({ query: "", listings: "main" }));
  });

  it("is on for a link from before it existed, and follows an edited URL", async () => {
    mockApi();
    open("#/?q=piotroski_f+%3E%3D+7&sort=symbol");
    expect(await allListings()).toBeChecked();
    expect(calls).toEqual([{ query: "piotroski_f >= 7" }]);

    window.location.hash = "#/?q=piotroski_f+%3E%3D+7&sort=symbol&listings=main";
    await waitFor(() => expect(last()).toEqual({ query: "piotroski_f >= 7", listings: "main" }));
    expect(await allListings()).not.toBeChecked();
  });

  it("does not hide a listing the query names", async () => {
    mockApi();
    open("#/?q=symbol+%3D+%27R6C0.F%27&listings=main");
    const box = await allListings();
    expect(box).toBeChecked();
    expect(box).toBeDisabled();
    expect(calls).toEqual([{ query: "symbol = 'R6C0.F'" }]);
    expect(namesListings("piotroski_f > 5 AND exchange = 'LSE'")).toBe(true);
    expect(namesListings("piotroski_f > 5 AND country = 'GB'")).toBe(false);
  });

  it("is not there on a dataset that does not know its main listings", async () => {
    mockApi({ hasMain: false });
    open("#/");
    await waitFor(() => expect(rtl.getByText("snapshot ✓", { exact: false })).toBeInTheDocument());
    expect(rtl.queryByRole("checkbox", { name: "All listings" })).not.toBeInTheDocument();
  });

  it("makes a link that keeps its meaning when the dataset learns them", async () => {
    mockApi({ hasMain: false });
    open("#/?q=piotroski_f+%3E%3D+7&listings=main");
    await waitFor(() => expect(rtl.getByText("R6C0.F")).toBeInTheDocument());
    // these rows are every listing: so says the link, and the one of a row
    await waitFor(() => expect(window.location.hash).not.toContain("listings"));
    expect(rtl.getByRole("link", { name: /R6C0\.F/ }).getAttribute("href")).not.toContain("listings");
    expect(calls).toHaveLength(1);
  });

  it("stays on what is shown when the other set could not be read", async () => {
    mockApi();
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: () => "blob:x", revokeObjectURL: () => {} }));
    open("#/");
    const box = await allListings();
    await waitFor(() => expect(rtl.getByText("SHEL.L")).toBeInTheDocument());
    broken = true;
    fireEvent.click(box);
    await waitFor(() => expect(calls).toHaveLength(2));
    await waitFor(() => expect(rtl.getByText(/500/)).toBeInTheDocument());
    expect(box).not.toBeChecked();
    expect(window.location.hash).toContain("listings=main");
    fireEvent.click(rtl.getByRole("button", { name: /Export all results/ }));
    await waitFor(() => expect(exported).toContain("listings=main"));
    // and the next screen is over what the switch says
    broken = false;
    fireEvent.click(rtl.getByRole("button", { name: "Screen" }));
    await waitFor(() => expect(last()).toEqual({ query: "", listings: "main" }));
  });

  it("comes back after a query that names a listing", async () => {
    mockApi();
    open("#/?q=symbol+%3D+%27R6C0.F%27&listings=main");
    expect(await allListings()).toBeChecked();
    fireEvent.click(rtl.getByRole("button", { name: /^Preset/ }));
    fireEvent.click(await rtl.findByText("Strong"));
    await waitFor(() => expect(last()).toEqual({ query: "piotroski_f >= 7", listings: "main" }));
  });

  it("is offered when the main listings alone match nothing", async () => {
    mockApi({ mainRows: 0 });
    open("#/?q=piotroski_f+%3E%3D+7&listings=main");
    fireEvent.click(await rtl.findByRole("button", { name: "Screen all listings" }));
    await waitFor(() => expect(rtl.getByText("SHEL.L")).toBeInTheDocument());
    expect(last()).toEqual({ query: "piotroski_f >= 7" });
  });

  it("applies to the export", async () => {
    mockApi();
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: () => "blob:x", revokeObjectURL: () => {} }));
    open("#/");
    await allListings();
    fireEvent.click(rtl.getByRole("button", { name: /Export all results/ }));
    await waitFor(() => expect(exported).toContain("listings=main"));
    expect(exportCsvUrl("", null)).not.toContain("listings");
  });
});

describe("saved screens", () => {
  it("keep their listings; a shipped preset follows the switch", async () => {
    localStorage.setItem(
      "crible.custom-presets",
      JSON.stringify([
        { id: "custom-old", name: "Old", description: "", dsl: "piotroski_f >= 5" },
        { id: "custom-new", name: "New", description: "", dsl: "piotroski_f >= 6", listings: "main" },
      ]),
    );
    mockApi();
    open("#/");
    await allListings();
    const pick = async (name: string) => {
      fireEvent.click(rtl.getByRole("button", { name: /^Preset/ }));
      fireEvent.click(await rtl.findByText(name));
    };
    await pick("Strong");
    await waitFor(() => expect(last()).toEqual({ query: "piotroski_f >= 7", listings: "main" }));
    await pick("Old");
    await waitFor(() => expect(last()).toEqual({ query: "piotroski_f >= 5" }));
    expect(await allListings()).toBeChecked();
    await pick("New");
    await waitFor(() => expect(last()).toEqual({ query: "piotroski_f >= 6", listings: "main" }));
    expect(await allListings()).not.toBeChecked();
  });
});

describe("static client", () => {
  const client = (columns: string[]) => {
    const sql: string[] = [];
    const runner: QueryRunner = {
      async query(text) {
        sql.push(text);
        if (text.startsWith("DESCRIBE")) {
          return columns.map((c) => ({ column_name: c, column_type: c === "main_listing" ? "BOOLEAN" : "DOUBLE" }));
        }
        return [];
      },
    };
    const fetchImpl = (async () => ({ ok: true, status: 200, json: async () => ({ schema: 1 }) })) as unknown as typeof fetch;
    return { sql, client: createStaticClient({ runner: async () => runner, fetchImpl, baseUrl: "/" }) };
  };

  it("filters the rows, the count and the funnel, whatever the query", async () => {
    const { sql, client: c } = client(["symbol", "roe", "main_listing"]);
    const answer = await c.screen("roe > 1 OR roe < 0", null, 2, 10, undefined, true);
    expect(answer.listings).toBe("main");
    const screens = sql.filter((s) => s.includes("FROM snapshot_latest"));
    expect(screens).toHaveLength(2); // the page, then the count past the last one
    for (const text of screens) expect(text).toMatch(/WHERE \(.* OR .*\) AND main_listing/);
    await c.funnel(["roe > 1", "roe < 9"], true);
    expect(sql[sql.length - 1]).toMatch(/FROM snapshot_latest WHERE main_listing$/);
    await c.funnel(["roe > 1", "roe < 9"]);
    expect(sql[sql.length - 1]).toMatch(/FROM snapshot_latest$/);
  });

  it("runs over every listing of a dataset without the column", async () => {
    const { sql, client: c } = client(["symbol", "roe"]);
    const answer = await c.screen("roe > 1", null, 1, 10, undefined, true);
    expect(answer.listings).toBe("all");
    expect(sql.join("\n")).not.toContain("main_listing");
  });
});
