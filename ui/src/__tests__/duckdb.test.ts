// DuckDB-WASM bootstrap (static mode) over a mocked engine — jsdom has no
// wasm: the EH bundle only (no MVP fallback shipped), range reads on, nothing
// materialised, file names SQL-escaped, and a failed or abandoned init never
// leaks its worker.

import { beforeEach, describe, expect, it, vi } from "vitest";
import duckdbSource from "../data/duckdb.ts?raw";

const state = vi.hoisted(() => ({
  sql: [] as string[],
  files: [] as [string, string][],
  config: null as unknown,
  failInstantiate: false,
  terminated: 0,
}));

vi.mock("@duckdb/duckdb-wasm", () => {
  class AsyncDuckDB {
    async instantiate() {
      if (state.failInstantiate) throw new Error("wasm instantiate failed");
    }
    async open(config: unknown) {
      state.config = config;
    }
    async registerFileURL(name: string, url: string) {
      state.files.push([name, url]);
    }
    async connect() {
      return {
        query: async (sql: string) => {
          state.sql.push(sql);
          return { toArray: () => [] };
        },
        prepare: async () => ({ query: async () => ({ toArray: () => [] }), close: async () => {} }),
      };
    }
  }
  return {
    AsyncDuckDB,
    VoidLogger: class {},
    DuckDBDataProtocol: { HTTP: 4 },
    selectBundle: async (bundles: Record<string, unknown>) => bundles.eh ?? bundles.mvp,
  };
});

const BROWSER = {
  latest: "latest-ab.parquet",
  columns: ["symbol", "period", 'odd"name'],
  universe: "universe-cd.parquet",
  history: { prefix: "history-ab-", first_symbols: ["A", "K"] },
};

class FakeWorker {
  constructor(public url: string) {}
  terminate() {
    state.terminated += 1;
  }
}

beforeEach(() => {
  state.sql.length = 0;
  state.files.length = 0;
  state.failInstantiate = false;
  state.terminated = 0;
  vi.stubGlobal("Worker", FakeWorker);
});

describe("createDuckDbRunner", () => {
  it("asks for byte ranges: duckdb-wasm downloads whole files by default", async () => {
    const { createDuckDbRunner } = await import("../data/duckdb");
    await createDuckDbRunner("/", BROWSER);
    expect(state.config).toEqual({
      filesystem: { forceFullHTTPReads: false, allowFullHTTPReads: true, reliableHeadRequests: false },
    });
  });

  it("holds no company data: views over the published files, under a memory limit", async () => {
    const { createDuckDbRunner } = await import("../data/duckdb");
    await createDuckDbRunner("/", BROWSER);
    expect(state.sql.filter((s) => /CREATE (TEMP )?TABLE/.test(s))).toEqual([]);
    expect(state.sql).toContain(
      `CREATE VIEW snapshot_latest AS SELECT "symbol", "period", "odd""name" FROM read_parquet('latest-ab.parquet')`,
    );
    const limit = state.sql.findIndex((s) => s.startsWith("SET memory_limit"));
    expect(limit).toBeGreaterThanOrEqual(0);
    expect(limit).toBeLessThan(state.sql.findIndex((s) => s.includes("read_parquet")));
    // neither the complete snapshot nor a history shard is touched at boot
    expect(state.files.map(([name]) => name)).toEqual(["universe-cd.parquet", "latest-ab.parquet"]);
  });

  it("still opens a dataset exported before the browser files existed", async () => {
    const { createDuckDbRunner } = await import("../data/duckdb");
    await createDuckDbRunner("/", null);
    expect(state.files.map(([name]) => name)).toEqual(["universe.parquet", "snapshot.parquet"]);
    const table = state.sql.find((s) => s.startsWith("CREATE TABLE"));
    expect(table).toMatch(/PARTITION BY symbol ORDER BY period DESC/);
    expect(table).not.toMatch(/SELECT \*/); // row numbers only, never the rows
    expect(state.sql.some((s) => s.startsWith("CREATE VIEW snapshot_latest"))).toBe(true);
  });

  it("registers a file the first time a query reads it", async () => {
    const { createDuckDbRunner } = await import("../data/duckdb");
    const runner = await createDuckDbRunner("/crible/", BROWSER);
    await runner.query("SELECT 1", [], ["history-ab-003.parquet"]);
    await runner.query("SELECT 2", ["X"], ["history-ab-003.parquet"]);
    expect(state.files.slice(2)).toEqual([
      ["history-ab-003.parquet", "http://localhost:3000/crible/data/history-ab-003.parquet"],
    ]);
  });

  it("escapes quotes in file names", async () => {
    const { createDuckDbRunner } = await import("../data/duckdb");
    await createDuckDbRunner("/", { ...BROWSER, latest: "it's.parquet" });
    expect(state.sql.some((s) => s.includes("read_parquet('it''s.parquet')"))).toBe(true);
  });

  it("stops the worker when nobody waits for the boot any more", async () => {
    const { createDuckDbRunner } = await import("../data/duckdb");
    const abort = new AbortController();
    const boot = createDuckDbRunner("/", BROWSER, abort.signal);
    abort.abort();
    expect(state.terminated).toBe(1);
    await boot;
  });

  it("terminates the worker when init fails", async () => {
    state.failInstantiate = true;
    const { createDuckDbRunner } = await import("../data/duckdb");
    await expect(createDuckDbRunner("/")).rejects.toThrow(/instantiate/);
    expect(state.terminated).toBe(1);
  });

  it("ships the EH bundle only — no MVP wasm in the static build", () => {
    expect(duckdbSource).not.toMatch(/duckdb-mvp|browser-mvp/);
  });
});

describe("self-hosted extensions", () => {
  it("loads parquet from the site's own duckdb-ext folder first", async () => {
    const { createDuckDbRunner } = await import("../data/duckdb");
    await createDuckDbRunner("/crible/");
    const set = state.sql.find((s) => s.startsWith("SET custom_extension_repository"));
    expect(set).toMatch(/\/crible\/duckdb-ext'$/);
    expect(state.sql.indexOf("LOAD parquet")).toBeGreaterThan(state.sql.indexOf(set!));
    expect(state.sql.indexOf("LOAD parquet")).toBeLessThan(
      state.sql.findIndex((s) => s.includes("read_parquet(")),
    );
  });

  it("the pinned extension version is the one the wasm bundle carries", async () => {
    const { readFileSync } = await import("node:fs");
    const manifest = JSON.parse(readFileSync("duckdb-extensions.json", "utf8"));
    const wasm = readFileSync("node_modules/@duckdb/duckdb-wasm/dist/duckdb-eh.wasm");
    expect(wasm.includes(Buffer.from(manifest.duckdb))).toBe(true);
  });
});
