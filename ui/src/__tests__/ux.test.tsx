// UX critique fixes — every screen is a permalink (#/?q=…&sort=…), sorting
// and paging run in the engine (never a client-side sort of one page), the
// grid and search are keyboard-first, presets group in a popover, the query
// bar autocompletes fields and recalls history, scores are never color-only,
// and the status observatory stays live.

import { act, fireEvent, render, screen as rtl, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App, { PAGE_SIZE } from "../App";
import { parseHash } from "../router";
import { SearchBox } from "../components/SearchBox";
import { PresetsMenu } from "../components/PresetsMenu";
import { StatusView } from "../components/StatusView";

const ROWS = [
  { symbol: "AIR.PA", name: "Airbus", country: "FR", sector: "Industrials", piotroski_f: 8 },
  { symbol: "SAP.DE", name: "SAP", country: "DE", sector: "Tech", piotroski_f: 7 },
];

const screenCalls: { query: string; sort: string | null; page: number }[] = [];

function mockApi(total = 2) {
  screenCalls.length = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (String(url) === "/api/screen") {
        const body = JSON.parse(String(init?.body ?? "{}"));
        screenCalls.push({ query: body.query, sort: body.sort ?? null, page: body.page });
        return { ok: true, status: 200, json: async () => ({ rows: ROWS, total, page: body.page, tookMs: 1 }) };
      }
      if (String(url) === "/api/presets") {
        return {
          ok: true, status: 200,
          json: async () => [
            { id: "piotroski-strong", name: "Piotroski strong", description: "d", dsl: "piotroski_f >= 7" },
            { id: "top-ranked", name: "Top ranked", description: "d", dsl: "composite_rank >= 80" },
          ],
        };
      }
      if (String(url) === "/api/status") {
        return { ok: true, status: 200, json: async () => ({ universe: 8, snapshot: true }) };
      }
      if (String(url) === "/api/fields") {
        return {
          ok: true, status: 200,
          json: async () => [
            { name: "piotroski_f", type: "number" },
            { name: "altman_z", type: "number" },
            { name: "return_on_equity", type: "number" },
          ],
        };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    }),
  );
}

beforeEach(() => {
  vi.restoreAllMocks();
  window.location.hash = "#/";
  localStorage.clear();
});

afterEach(() => {
  window.location.hash = "#/";
});

describe("screen permalinks", () => {
  it("restores query and sort from the URL on load", async () => {
    window.location.hash = "#/?q=altman_z%20%3E%202.99&sort=-altman_z";
    mockApi();
    render(<App />);
    await waitFor(() => expect(screenCalls.length).toBe(1));
    expect(screenCalls[0]).toEqual({ query: "altman_z > 2.99", sort: "-altman_z", page: 1 });
    expect((rtl.getByLabelText("DSL query") as HTMLInputElement).value).toBe("altman_z > 2.99");
  });

  it("writes the ran query into the hash so the screen is shareable", async () => {
    mockApi();
    render(<App />);
    await waitFor(() => expect(rtl.getAllByText("AIR.PA").length).toBeGreaterThan(0));
    // blank default: q= is meaningful (full snapshot), default sort is explicit
    await waitFor(() => expect(window.location.hash).toContain("q="));
    expect(window.location.hash).toContain("sort=-composite_rank");
  });

  it("the blank default screens the full snapshot sorted by composite rank", async () => {
    mockApi();
    render(<App />);
    await waitFor(() => expect(screenCalls.length).toBe(1));
    expect(screenCalls[0]).toEqual({ query: "", sort: "-composite_rank", page: 1 });
  });
});

describe("coming back to the screener", () => {
  it("keeps the screen in the address, without running it again", async () => {
    window.location.hash = "#/?q=altman_z%20%3E%202.99&sort=-altman_z&listings=main";
    mockApi();
    render(<App />);
    await waitFor(() => expect(rtl.getAllByText("AIR.PA").length).toBeGreaterThan(0));
    const address = window.location.hash;

    window.location.hash = "#/status";
    await rtl.findByRole("heading", { name: "Status" });
    window.location.hash = "#/"; // the Screener pill, and the wordmark
    const input = (await rtl.findByLabelText("DSL query")) as HTMLInputElement;
    expect(rtl.getAllByText("AIR.PA").length).toBeGreaterThan(0);
    // what is on screen is what a refresh or a shared link brings back
    await waitFor(() => expect(window.location.hash).toBe(address));

    fireEvent.change(input, { target: { value: "altman_z > 5" } });
    window.location.hash = "#/";
    await waitFor(() => expect(window.location.hash).toBe(address));
    expect(input.value).toBe("altman_z > 5"); // a query being typed stays
    expect(screenCalls.length).toBe(1);
  });
});

// a screen endpoint whose responses resolve only when the test says so —
// the shape of a slow first load racing a faster follow-up
function deferredScreenApi() {
  const pending = new Map<string, (rows: Record<string, unknown>[]) => void>();
  screenCalls.length = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (String(url) === "/api/screen") {
        const body = JSON.parse(String(init?.body ?? "{}"));
        screenCalls.push({ query: body.query, sort: body.sort ?? null, page: body.page });
        const rows = await new Promise<Record<string, unknown>[]>((resolve) =>
          pending.set(body.query, resolve));
        return {
          ok: true, status: 200,
          json: async () => ({ rows, total: rows.length, page: body.page, tookMs: 1 }),
        };
      }
      if (String(url) === "/api/presets") {
        return {
          ok: true, status: 200,
          json: async () => [
            { id: "top-ranked", name: "Top ranked", description: "d", dsl: "composite_rank >= 80" },
          ],
        };
      }
      if (String(url) === "/api/status") {
        return { ok: true, status: 200, json: async () => ({ universe: 8, snapshot: true }) };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    }),
  );
  return pending;
}

describe("request races", () => {
  it("a stale screen response never overwrites the newer one", async () => {
    window.location.hash = "#/?q=altman_z%20%3E%202.99";
    const pending = deferredScreenApi();
    render(<App />);
    await waitFor(() => expect(pending.has("altman_z > 2.99")).toBe(true));

    // the slow first load is still in flight when a preset is picked
    fireEvent.click(await rtl.findByRole("button", { name: "Presets" }));
    fireEvent.click(rtl.getByText("Top ranked"));
    await waitFor(() => expect(pending.has("composite_rank >= 80")).toBe(true));

    await act(async () => pending.get("composite_rank >= 80")!([ROWS[1]]));
    await waitFor(() => expect(rtl.getAllByText("SAP.DE").length).toBeGreaterThan(0));
    await act(async () => pending.get("altman_z > 2.99")!([ROWS[0]]));

    // the newer screen stays: rows, URL and the ran query all belong to it
    expect(rtl.queryByText("AIR.PA")).not.toBeInTheDocument();
    expect(rtl.getAllByText("SAP.DE").length).toBeGreaterThan(0);
    expect(parseHash(window.location.hash).q).toBe("composite_rank >= 80");
  });

  it("Enter does not start a second screen while one is running", async () => {
    const pending = deferredScreenApi();
    render(<App />);
    await waitFor(() => expect(screenCalls.length).toBe(1));
    const input = rtl.getByLabelText("DSL query") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "piotroski_f >= 7" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20)); // let a stray run reach fetch
    });
    expect(screenCalls.length).toBe(1);
    await act(async () => pending.get("")!(ROWS));
  });

  it("a sort click while a screen runs never supersedes it", async () => {
    const pending = deferredScreenApi();
    render(<App />);
    await waitFor(() => expect(screenCalls.length).toBe(1));
    await act(async () => pending.get("")!(ROWS));
    await waitFor(() => expect(rtl.getAllByText("AIR.PA").length).toBeGreaterThan(0));

    const input = rtl.getByLabelText("DSL query") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "piotroski_f >= 7" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(pending.has("piotroski_f >= 7")).toBe(true));
    fireEvent.click(rtl.getByRole("button", { name: /^Piotroski F/ }));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(screenCalls.length).toBe(2); // no re-sort of the OLD query started
    await act(async () => pending.get("piotroski_f >= 7")!([ROWS[1]]));
    expect(parseHash(window.location.hash).q).toBe("piotroski_f >= 7");
  });

  it("a corrected URL re-runs the screen after the first one failed", async () => {
    mockApi();
    const working = globalThis.fetch;
    let failedOnce = false;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (String(url) === "/api/screen" && !failedOnce) {
          failedOnce = true;
          const body = JSON.parse(String(init?.body ?? "{}"));
          screenCalls.push({ query: body.query, sort: body.sort ?? null, page: body.page });
          return {
            ok: false,
            status: 422,
            json: async () => ({
              detail: { error: "unknown field 'piotroski' at position 0", position: 0, hint: null },
            }),
          };
        }
        return working(url, init);
      }),
    );
    window.location.hash = `#/?q=${encodeURIComponent("piotroski >= 7")}`;
    render(<App />);
    await waitFor(() => expect(rtl.getByText(/unknown field 'piotroski'/)).toBeInTheDocument());
    // the user fixes the permalink by hand (or presses Back/Forward)
    window.location.hash = `#/?q=${encodeURIComponent("piotroski_f >= 7")}`;
    await waitFor(() => expect(screenCalls.length).toBe(2));
    expect(screenCalls[1].query).toBe("piotroski_f >= 7");
    await waitFor(() => expect(rtl.getAllByText("AIR.PA").length).toBeGreaterThan(0));
  });

  it("a URL edit that only changes the sort re-runs the screen", async () => {
    mockApi();
    render(<App />);
    await waitFor(() => expect(window.location.hash).toContain("sort=-composite_rank"));
    window.location.hash = "#/?q=&sort=-altman_z";
    await waitFor(() => expect(screenCalls.length).toBe(2));
    expect(screenCalls[1]).toEqual({ query: "", sort: "-altman_z", page: 1 });
  });
});

describe("the grid's scroll position", () => {
  it("starts at the first row of the next page, and keeps its columns in view", async () => {
    mockApi(1200);
    render(<App />);
    await waitFor(() => expect(rtl.getAllByText("AIR.PA").length).toBeGreaterThan(0));
    const grid = document.querySelector(".grid-wrap") as HTMLElement;
    grid.scrollTop = 5000;
    grid.scrollLeft = 300;
    fireEvent.click(rtl.getByRole("button", { name: "Next page" }));
    await rtl.findByText(/page 2/);
    expect(document.querySelector(".grid-wrap")).toBe(grid);
    expect(grid.scrollTop).toBe(0);
    expect(grid.scrollLeft).toBe(300);

    grid.scrollTop = 5000;
    fireEvent.click(rtl.getByRole("button", { name: /^Piotroski F/ }));
    await waitFor(() => expect(screenCalls.length).toBe(3));
    await waitFor(() => expect(grid.scrollTop).toBe(0));
  });
});

describe("export", () => {
  it("the blank default screen is exportable (q='' is a real screen)", async () => {
    mockApi();
    render(<App />);
    await waitFor(() => expect(rtl.getAllByText("AIR.PA").length).toBeGreaterThan(0));
    expect(rtl.getByRole("button", { name: /Export all results/ })).toBeEnabled();
  });

  it("downloads the CSV without leaving the app, and says when it was cut", async () => {
    mockApi();
    const working = globalThis.fetch;
    const exports: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (String(url).startsWith("/api/screen.csv")) {
          exports.push(String(url));
          return {
            ok: true,
            status: 200,
            headers: new Headers({ "X-Crible-Truncated": "25000" }),
            blob: async () => new Blob(["symbol\nAIR.PA\n"], { type: "text/csv" }),
          };
        }
        return working(url, init);
      }),
    );
    const created = vi.fn(() => "blob:csv");
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: created, revokeObjectURL: vi.fn() }));
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    render(<App />);
    await waitFor(() => expect(rtl.getAllByText("AIR.PA").length).toBeGreaterThan(0));
    fireEvent.click(rtl.getByRole("button", { name: /Export all results/ }));
    await waitFor(() => expect(click).toHaveBeenCalled());
    expect(exports).toHaveLength(1);
    expect(created).toHaveBeenCalled();
    expect(await rtl.findByText(/first 10,000 of 25,000 rows/)).toBeInTheDocument();

    // the note describes THAT export: the next screen clears it
    window.location.hash = `#/?q=${encodeURIComponent("piotroski_f >= 7")}`;
    await waitFor(() => expect(rtl.queryByText(/first 10,000 of 25,000 rows/)).not.toBeInTheDocument());
  });

  it("an export the server refuses shows its error and keeps the app", async () => {
    mockApi();
    const working = globalThis.fetch;
    let exports = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (!String(url).startsWith("/api/screen.csv")) return working(url, init);
        exports += 1;
        // the first export is cut at the cap, the second one is refused
        return exports === 1
          ? {
              ok: true,
              status: 200,
              headers: new Headers({ "X-Crible-Truncated": "25000" }),
              blob: async () => new Blob(["symbol\n"], { type: "text/csv" }),
            }
          : { ok: false, status: 404, json: async () => ({ detail: "no snapshot yet" }) };
      }),
    );
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:csv"), revokeObjectURL: vi.fn() }));
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    render(<App />);
    await waitFor(() => expect(rtl.getAllByText("AIR.PA").length).toBeGreaterThan(0));
    fireEvent.click(rtl.getByRole("button", { name: /Export all results/ }));
    expect(await rtl.findByText(/first 10,000 of 25,000 rows/)).toBeInTheDocument();
    await waitFor(() => expect(rtl.getByRole("button", { name: /Export all results/ })).toBeEnabled());
    fireEvent.click(rtl.getByRole("button", { name: /Export all results/ }));
    expect(await rtl.findByText(/no snapshot yet/)).toBeInTheDocument();
    // the refused export does not keep the previous export's note
    expect(rtl.queryByText(/first 10,000 of 25,000 rows/)).not.toBeInTheDocument();
    expect(rtl.getByRole("button", { name: /Export all results/ })).toBeEnabled();
  });
});

describe("engine sort + pagination", () => {
  it("clicking a header re-screens with an engine sort, descending first", async () => {
    mockApi();
    render(<App />);
    await waitFor(() => expect(screenCalls.length).toBe(1));

    fireEvent.click(rtl.getByRole("button", { name: /^Piotroski F/ }));
    await waitFor(() => expect(screenCalls.length).toBe(2));
    expect(screenCalls[1]).toEqual({ query: "", sort: "-piotroski_f", page: 1 });
    await waitFor(() =>
      expect(document.querySelector('th[aria-sort="descending"]')).not.toBeNull());

    fireEvent.click(rtl.getByRole("button", { name: /^Piotroski F/ }));
    await waitFor(() => expect(screenCalls.length).toBe(3));
    expect(screenCalls[2].sort).toBe("piotroski_f"); // second click = ascending

    // third click: back to the default order — never an unsorted screen a
    // reload would then sort differently
    fireEvent.click(rtl.getByRole("button", { name: /^Piotroski F/ }));
    await waitFor(() => expect(screenCalls.length).toBe(4));
    expect(screenCalls[3].sort).toBe("-composite_rank");
  });

  it("a permalink without a sort reads the default order, cold or navigated", async () => {
    // a cold load of #/?q=x sorted by composite rank; the same URL reached
    // by editing the hash of an open app screened unsorted
    mockApi();
    render(<App />);
    await waitFor(() => expect(screenCalls.length).toBe(1));
    expect(screenCalls[0].sort).toBe("-composite_rank");
    window.location.hash = `#/?q=${encodeURIComponent("piotroski_f >= 7")}`;
    await waitFor(() => expect(screenCalls.length).toBe(2));
    expect(screenCalls[1]).toEqual({ query: "piotroski_f >= 7", sort: "-composite_rank", page: 1 });
  });

  it("pages through large result sets in the engine", async () => {
    mockApi(PAGE_SIZE * 2 + 1); // 3 pages
    render(<App />);
    await waitFor(() => expect(screenCalls.length).toBe(1));
    expect(rtl.getByText(/page 1 \/ 3/)).toBeInTheDocument();

    fireEvent.click(rtl.getByRole("button", { name: "Next page" }));
    await waitFor(() => expect(screenCalls.length).toBe(2));
    expect(screenCalls[1].page).toBe(2);
    expect(rtl.getByText(/page 2 \/ 3/)).toBeInTheDocument();
  });

  it("renders symbols as real links carrying the current screen", async () => {
    mockApi();
    render(<App />);
    await waitFor(() => expect(rtl.getAllByText("AIR.PA").length).toBeGreaterThan(0));
    const link = rtl.getByRole("link", { name: "AIR.PA" }) as HTMLAnchorElement;
    expect(link.getAttribute("href")).toContain("#/company/AIR.PA");
    // the blank screen travels too: q= (meaningful) + the explicit sort
    expect(link.getAttribute("href")).toContain("q=");
    expect(link.getAttribute("href")).toContain("sort=-composite_rank");
  });
});

describe("query bar accelerators", () => {
  it("autocompletes field names — Tab inserts the suggestion", async () => {
    mockApi();
    render(<App />);
    await waitFor(() => expect(screenCalls.length).toBe(1));
    const input = rtl.getByLabelText("DSL query") as HTMLInputElement;

    fireEvent.change(input, { target: { value: "altm" } });
    await waitFor(() => expect(rtl.getByText("altman_z")).toBeInTheDocument());
    fireEvent.keyDown(input, { key: "Tab" });
    expect(input.value).toBe("altman_z ");
    expect(rtl.queryByText(/Altman Z ·/)).not.toBeInTheDocument(); // dropdown closed
  });

  it("ArrowUp recalls the last ran query when no suggestions are open", async () => {
    mockApi();
    render(<App />);
    await waitFor(() => expect(screenCalls.length).toBe(1));
    const input = rtl.getByLabelText("DSL query") as HTMLInputElement;

    // the blank default is never pushed to history — seed a real query first
    fireEvent.change(input, { target: { value: "piotroski_f >= 7" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(screenCalls.length).toBe(2));

    fireEvent.change(input, { target: { value: "" } });
    fireEvent.keyDown(input, { key: "ArrowUp" });
    expect(input.value).toBe("piotroski_f >= 7");
  });

  it("scores carry a non-color verdict glyph", async () => {
    mockApi();
    render(<App />);
    await waitFor(() => expect(rtl.getAllByText(/✓/).length).toBeGreaterThan(0)); // piotroski 8 ≥ 7
  });
});

describe("status observatory", () => {
  it("auto-refreshes every 30 s and shows when the view was refreshed", async () => {
    let calls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        // the merged page also fetches /api/providers — only count status polls
        if (String(url) === "/api/providers") {
          return { ok: true, status: 200, json: async () => [] };
        }
        calls += 1;
        return {
          ok: true, status: 200,
          json: async () => ({
            universe: 8, snapshot: true,
            ingest: { coverage_pct: 1.2, crawled: 100, universe: 8, ts: 1_784_000_000 },
          }),
        };
      }),
    );
    vi.useFakeTimers();
    try {
      render(<StatusView pref="dark" onPref={() => {}} />);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0); // flush the initial load
      });
      expect(calls).toBe(1);
      expect(rtl.getByText(/auto-refreshes every 30 s/)).toBeInTheDocument();
      expect(rtl.getByText(/crawl heartbeat/)).toBeInTheDocument();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
      expect(calls).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("search keyboard support", () => {
  it("ArrowDown + Enter picks the active option", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({
        ok: true, status: 200,
        json: async () => [
          { symbol: "AIR.PA", name: "Airbus", country: "FR", sector: "Industrials" },
          { symbol: "AIRBNB", name: "Airbnb", country: "US", sector: "Consumer" },
        ],
      })),
    );
    const onPick = vi.fn();
    render(<SearchBox onPick={onPick} />);
    const input = rtl.getByLabelText("Search the universe");
    fireEvent.change(input, { target: { value: "air" } });
    await waitFor(() => expect(rtl.getByRole("listbox")).toBeInTheDocument());

    fireEvent.keyDown(input, { key: "ArrowDown" });
    fireEvent.keyDown(input, { key: "ArrowDown" });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onPick).toHaveBeenCalledWith("AIRBNB");
    expect(input.getAttribute("aria-expanded")).toBe("false");
  });

  it("Enter alone picks the first hit", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({
        ok: true, status: 200,
        json: async () => [{ symbol: "MC.PA", name: "LVMH", country: "FR", sector: "Consumer" }],
      })),
    );
    const onPick = vi.fn();
    render(<SearchBox onPick={onPick} />);
    const input = rtl.getByLabelText("Search the universe");
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onPick).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: "lvmh" } });
    await waitFor(() => expect(rtl.getByRole("listbox")).toBeInTheDocument());
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onPick).toHaveBeenCalledWith("MC.PA");
  });

  it("Enter never picks a hit of what was typed before", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => ({
        ok: true, status: 200,
        json: async () => [{ symbol: String(url).includes("lvmh") ? "MC.PA" : "AIR.PA", name: "x", country: "FR", sector: "x" }],
      })),
    );
    const onPick = vi.fn();
    render(<SearchBox onPick={onPick} />);
    const input = rtl.getByLabelText("Search the universe");
    fireEvent.change(input, { target: { value: "air" } });
    await waitFor(() => expect(rtl.getByText("AIR.PA")).toBeInTheDocument());
    fireEvent.change(input, { target: { value: "lvmh" } });
    fireEvent.keyDown(input, { key: "Enter" }); // the list still shows AIR.PA
    expect(onPick).not.toHaveBeenCalled();
    await waitFor(() => expect(rtl.getByText("MC.PA")).toBeInTheDocument());
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onPick).toHaveBeenCalledWith("MC.PA");
  });
});

// App-level mock where the screen rows carry the curated keys — the grid
// only renders columns present in rows[0] (availableColumns)
function mockPresetColumnsApi() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const path = String(url).split("?")[0];
      if (path === "/api/screen") {
        return {
          ok: true, status: 200,
          json: async () => ({
            rows: [{
              symbol: "AIR.PA", name: "Airbus", country: "FR", sector: "Industrials",
              composite_rank: 91, quality_rank: 88, piotroski_f: 8, fcf_margin: 0.12,
              market_cap_growth: null, // always-NaN column — must stay hidden
            }],
            total: 1, page: 1, tookMs: 1,
          }),
        };
      }
      if (path === "/api/presets") {
        return {
          ok: true, status: 200,
          json: async () => [{
            id: "top-ranked", name: "Top ranked", description: "d",
            dsl: "composite_rank >= 80", columns: ["composite_rank", "quality_rank"],
          }],
        };
      }
      if (path === "/api/status") {
        return { ok: true, status: 200, json: async () => ({ universe: 8, snapshot: true }) };
      }
      if (path === "/api/fields") return { ok: true, status: 200, json: async () => [] };
      if (path === "/api/providers") return { ok: true, status: 200, json: async () => [] };
      return { ok: false, status: 404, json: async () => ({}) };
    }),
  );
}

describe("presets popover", () => {
  it("survives saved presets that are not presets (hand-edited or foreign storage)", async () => {
    // an entry with a non-string id used to throw in the grouping on mount —
    // the root error boundary replaced the whole app
    localStorage.setItem(
      "crible.custom-presets",
      JSON.stringify([
        { id: 1, name: "numeric id", dsl: "piotroski_f >= 7" },
        { id: "custom-no-dsl", name: "object dsl", dsl: { op: ">" } },
        { id: "custom-no-name", dsl: "altman_z > 3" },
        null,
        { id: "custom-good", name: "Good one", description: "custom preset", dsl: "altman_z > 3" },
      ]),
    );
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({ ok: true, status: 200, json: async () => [] })),
    );
    render(<PresetsMenu onPick={vi.fn()} currentQuery="" activeDsl={null} />);
    fireEvent.click(await rtl.findByRole("button", { name: /preset/i }));
    expect(await rtl.findByText("Good one")).toBeInTheDocument();
    expect(rtl.queryByText("numeric id")).not.toBeInTheDocument();
    expect(rtl.queryByText("object dsl")).not.toBeInTheDocument();
  });

  it("groups presets, previews their DSL, and picks one", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) =>
        String(url) === "/api/presets"
          ? {
              ok: true, status: 200,
              json: async () => [
                { id: "piotroski-strong", name: "Piotroski strong", description: "d", dsl: "piotroski_f >= 7" },
                { id: "top-ranked", name: "Top ranked", description: "d", dsl: "composite_rank >= 80" },
              ],
            }
          : { ok: false, status: 404, json: async () => ({}) },
      ),
    );
    const onPick = vi.fn();
    render(<PresetsMenu onPick={onPick} currentQuery="roe > 0.15" activeDsl="piotroski_f >= 7" />);

    const trigger = await rtl.findByRole("button", { name: /Preset: Piotroski strong/ });
    fireEvent.click(trigger);
    expect(rtl.getByRole("group", { name: "Scores" })).toBeInTheDocument();
    expect(rtl.getByRole("group", { name: "Ranks" })).toBeInTheDocument();
    expect(rtl.getByText("composite_rank >= 80")).toBeInTheDocument(); // DSL visible, never hidden

    fireEvent.click(rtl.getByText("Top ranked"));
    // the whole preset travels: the DSL to run + the columns it wants visible
    expect(onPick).toHaveBeenCalledWith(
      expect.objectContaining({ id: "top-ranked", dsl: "composite_rank >= 80" }),
    );
  });

  it("picking a curated preset swaps the grid columns to its set", async () => {
    mockPresetColumnsApi();
    render(<App />);
    await waitFor(() => expect(rtl.getAllByText("AIR.PA").length).toBeGreaterThan(0));
    expect(rtl.getByRole("button", { name: /^Piotroski F/ })).toBeInTheDocument(); // a default

    fireEvent.click(await rtl.findByRole("button", { name: "Presets" }));
    fireEvent.click(rtl.getByText("Top ranked"));
    await waitFor(() =>
      expect(rtl.getByRole("button", { name: /^Quality rank/ })).toBeInTheDocument());
    expect(rtl.getByRole("button", { name: /^Composite rank/ })).toBeInTheDocument();
    // curated columns REPLACE the defaults; identity stays
    expect(rtl.queryByRole("button", { name: /^Piotroski F/ })).not.toBeInTheDocument();
    expect(rtl.getByRole("button", { name: /^Name/ })).toBeInTheDocument();
  });

  it("a hand-typed query surfaces the fields it references (union)", async () => {
    mockPresetColumnsApi();
    render(<App />);
    await waitFor(() => expect(rtl.getAllByText("AIR.PA").length).toBeGreaterThan(0));
    expect(rtl.queryByRole("button", { name: /^FCF margin/ })).not.toBeInTheDocument();

    const input = rtl.getByLabelText("DSL query") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "fcf_margin >= 0.05" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() =>
      expect(rtl.getByRole("button", { name: /^FCF margin/ })).toBeInTheDocument());
    // union path: never removes what was already visible
    expect(rtl.getByRole("button", { name: /^Piotroski F/ })).toBeInTheDocument();
  });

  it("the column picker never offers hidden (always-NaN / duplicate) columns", async () => {
    mockPresetColumnsApi();
    render(<App />);
    await waitFor(() => expect(rtl.getAllByText("AIR.PA").length).toBeGreaterThan(0));
    fireEvent.click(rtl.getByRole("button", { name: /^Columns/ }));
    expect(rtl.getByText("fcf_margin")).toBeInTheDocument(); // real column offered
    expect(rtl.queryByText("market_cap_growth")).not.toBeInTheDocument();
  });

  it("saves and deletes a custom preset inline", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({ ok: true, status: 200, json: async () => [] })),
    );
    render(<PresetsMenu onPick={() => {}} currentQuery="fcf_margin >= 0.05" activeDsl={null} />);
    fireEvent.click(await rtl.findByRole("button", { name: "Presets" }));

    fireEvent.change(rtl.getByLabelText("New preset name"), { target: { value: "Cash cows" } });
    fireEvent.submit(rtl.getByLabelText("New preset name").closest("form")!);
    const custom = rtl.getByRole("group", { name: "Custom" });
    expect(within(custom).getByText("Cash cows")).toBeInTheDocument();
    expect(within(custom).getByText("fcf_margin >= 0.05")).toBeInTheDocument();

    fireEvent.click(rtl.getByRole("button", { name: "Delete preset Cash cows" }));
    expect(rtl.queryByRole("group", { name: "Custom" })).not.toBeInTheDocument();
    expect(JSON.parse(localStorage.getItem("crible.custom-presets") ?? "[]")).toEqual([]);
    expect(rtl.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("asks before it replaces a preset that another tab saved", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({ ok: true, status: 200, json: async () => [] })),
    );
    render(<PresetsMenu onPick={() => {}} currentQuery="fcf_margin >= 0.05" activeDsl={null} />);
    fireEvent.click(await rtl.findByRole("button", { name: "Presets" }));
    const theirs = { id: "custom-cash-cows", name: "Cash cows", description: "custom preset", dsl: "roe > 0.2" };
    localStorage.setItem("crible.custom-presets", JSON.stringify([theirs]));
    const saved = () => JSON.parse(localStorage.getItem("crible.custom-presets") ?? "[]");

    fireEvent.change(rtl.getByLabelText("New preset name"), { target: { value: "Cash cows" } });
    fireEvent.click(rtl.getByRole("button", { name: "Save" }));
    expect(saved()).toEqual([theirs]);
    expect(rtl.getByText("roe > 0.2")).toBeInTheDocument();

    fireEvent.click(rtl.getByRole("button", { name: "Replace" }));
    expect(saved().map((p: { dsl: string }) => p.dsl)).toEqual(["fcf_margin >= 0.05"]);
  });

  describe("a preset opened here and changed elsewhere", () => {
    const cows = { id: "custom-cash-cows", name: "Cash cows", description: "custom preset", dsl: "fcf_margin >= 0.05", listings: "main" };
    const saved = () => JSON.parse(localStorage.getItem("crible.custom-presets") ?? "[]");
    const elsewhere = (...entries: object[]) => {
      localStorage.setItem("crible.custom-presets", JSON.stringify(entries));
      act(() => void window.dispatchEvent(new StorageEvent("storage", { key: "crible.custom-presets" })));
    };
    /** `run`: what the screen shows from now on; `save`: saves it under a name. */
    const openMenu = async (...entries: object[]) => {
      vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, status: 200, json: async () => [] })));
      localStorage.setItem("crible.custom-presets", JSON.stringify(entries));
      const menu = (dsl: string, mainOnly: boolean, ran: string | null) => (
        <PresetsMenu onPick={() => {}} currentQuery={dsl} activeDsl={ran} mainOnly={mainOnly} />
      );
      const { rerender } = render(menu("", true, null));
      const trigger = await rtl.findByRole("button", { name: /^Preset/ });
      const show = () => trigger.getAttribute("aria-expanded") === "true" || fireEvent.click(trigger);
      return {
        run: (dsl: string, mainOnly = true, ran: string | null = dsl) => rerender(menu(dsl, mainOnly, ran)),
        pick: (name: string) => {
          show();
          fireEvent.click(rtl.getByText(name, { selector: ".preset-name" }));
        },
        save: (name: string) => {
          show();
          fireEvent.change(rtl.getByLabelText("New preset name"), { target: { value: name } });
          fireEvent.submit(rtl.getByLabelText("New preset name").closest("form")!);
        },
      };
    };

    it("keeps that change however many times it is saved here", async () => {
      const { run, pick, save } = await openMenu(cows);
      pick("Cash cows");
      run(cows.dsl, false);
      elsewhere({ ...cows, dsl: "fcf_margin >= 0.3" });
      const { listings: _, ...everywhere } = cows;
      for (let i = 0; i < 2; i++) {
        save("Cash cows");
        expect(saved()).toEqual([{ ...everywhere, dsl: "fcf_margin >= 0.3" }]);
      }
    });

    it("asks first, also when another preset has the same query", async () => {
      const { listings: _, ...everywhere } = { ...cows, id: "custom-cash-cows-all", name: "Cash cows all" };
      const { run, pick, save } = await openMenu(cows, everywhere);
      pick("Cash cows all");
      run(cows.dsl, false);
      run("fcf_margin >= 0.1", false, cows.dsl);
      elsewhere(cows, { ...everywhere, dsl: "fcf_margin >= 0.2" });
      save("Cash cows all");
      expect(saved()[1].dsl).toBe("fcf_margin >= 0.2");
      fireEvent.click(rtl.getByRole("button", { name: "Replace anyway" }));
      expect(saved()[1]).toEqual({ ...everywhere, dsl: "fcf_margin >= 0.1" });
    });

    it("asks first, also when a permalink opened both", async () => {
      const other = { ...cows, id: "custom-cash-cows-all", name: "Cash cows all" };
      const { run, save } = await openMenu(cows, other);
      run(cows.dsl);
      run("fcf_margin >= 0.1", true, cows.dsl);
      elsewhere(cows, { ...other, dsl: "fcf_margin >= 0.2" });
      save("Cash cows all");
      expect(saved()[1].dsl).toBe("fcf_margin >= 0.2");
      expect(rtl.getByRole("button", { name: "Replace anyway" })).toBeInTheDocument();
    });

    const longer = "fcf_margin >= 0.05 and roe > 0.2";
    /** What is stored fits, and nothing longer. */
    const full = () => {
      const { setItem } = Storage.prototype;
      return vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
        if (value.includes(longer)) throw new DOMException("quota exceeded", "QuotaExceededError");
        setItem.call(this, key, value);
      });
    };

    it.each([["picked", true], ["typed again", false]])("is not said to be saved when it was not (%s)", async (_, isPicked) => {
      const { run, pick, save } = await openMenu(cows);
      if (isPicked) pick("Cash cows");
      run(longer);
      const setItem = full();
      for (let i = 0; i < 2; i++) {
        save("Cash cows");
        expect(rtl.getByRole("alert")).toHaveTextContent(/lost on reload/);
      }
      // what is listed is only on this page: opening it does not make it the saved one
      pick("Cash cows");
      setItem.mockRestore();
      save("Cash cows");
      expect(saved()).toEqual([{ ...cows, dsl: longer }]);
      expect(rtl.queryByRole("alert")).not.toBeInTheDocument();
    });

    it("still asks after a save that failed", async () => {
      const { run, pick, save } = await openMenu(cows);
      pick("Cash cows");
      run(longer);
      const setItem = full();
      save("Cash cows");
      setItem.mockRestore();
      elsewhere({ ...cows, dsl: "fcf_margin >= 0.3" });
      save("Cash cows");
      expect(saved()[0].dsl).toBe("fcf_margin >= 0.3");
      fireEvent.click(rtl.getByRole("button", { name: "Replace anyway" }));
      expect(saved()[0].dsl).toBe(longer);
    });
  });

  it("says so when storage refuses to keep a saved preset", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({ ok: true, status: 200, json: async () => [] })),
    );
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("quota exceeded", "QuotaExceededError");
    });
    render(<PresetsMenu onPick={() => {}} currentQuery="fcf_margin >= 0.05" activeDsl={null} />);
    fireEvent.click(await rtl.findByRole("button", { name: "Presets" }));

    fireEvent.change(rtl.getByLabelText("New preset name"), { target: { value: "Cash cows" } });
    fireEvent.submit(rtl.getByLabelText("New preset name").closest("form")!);
    // still listed for this session, but not claimed as kept
    expect(within(rtl.getByRole("group", { name: "Custom" })).getByText("Cash cows")).toBeInTheDocument();
    expect(rtl.getByRole("alert")).toHaveTextContent(/lost on reload/);
    setItem.mockRestore();
  });
});
