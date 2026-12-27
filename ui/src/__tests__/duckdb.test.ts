// DuckDB-WASM bootstrap (static mode) over a mocked engine — jsdom has no
// wasm: the EH bundle only (no MVP fallback shipped), range reads on, nothing
// materialised, file names SQL-escaped, and a failed or abandoned init never
// leaks its worker.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { bootProgress, setBootProgress } from "../data/boot-progress";
import duckdbSource from "../data/duckdb.ts?raw";

const state = vi.hoisted(() => ({
  sql: [] as string[],
  files: [] as [string, string][],
  params: [] as unknown[],
  config: null as unknown,
  failInstantiate: false,
  hangInstantiate: false,
  terminated: 0,
  workers: [] as EventTarget[],
}));

vi.mock("@duckdb/duckdb-wasm", () => {
  class AsyncDuckDB {
    async instantiate() {
      if (state.failInstantiate) throw new Error("wasm instantiate failed");
      if (state.hangInstantiate) await new Promise(() => {});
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
        prepare: async () => ({
          query: async (...params: unknown[]) => {
            // duckdb-wasm sends the parameters as JSON
            state.params = JSON.parse(JSON.stringify(params));
            return { toArray: () => [] };
          },
          close: async () => {},
        }),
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

class FakeWorker extends EventTarget {
  constructor(public url: string) {
    super();
    state.workers.push(this);
  }
  terminate() {
    state.terminated += 1;
  }
}

beforeEach(() => {
  state.sql.length = 0;
  state.files.length = 0;
  state.failInstantiate = false;
  state.hangInstantiate = false;
  state.terminated = 0;
  state.workers.length = 0;
  URL.createObjectURL = vi.fn(() => "blob:engine");
  URL.revokeObjectURL = vi.fn();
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

  it("sends a number JSON cannot carry as one it can, on the same side", async () => {
    const { createDuckDbRunner } = await import("../data/duckdb");
    const runner = await createDuckDbRunner("/", BROWSER);
    await runner.query("SELECT 1", [Infinity, -Infinity, 0.1, "x"]);
    expect(state.params).toEqual([Number.MAX_VALUE, -Number.MAX_VALUE, 0.1, "x"]);
    // written without an exponent it reads as an integer, and one between
    // 2^63 and 2^64 is refused ("Invalid column type")
    await runner.query("SELECT 1", [12345678901234567890, -12345678901234567890, 9e18]);
    expect(state.params).toEqual([2 ** 64, -(2 ** 64), 9e18]);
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

  it("starts nothing when it was abandoned before the engine, during the manifest", async () => {
    const { createDuckDbRunner } = await import("../data/duckdb");
    await expect(createDuckDbRunner("/", BROWSER, AbortSignal.abort())).rejects.toThrow();
    expect(state.workers).toHaveLength(0);
  });

  it("an abandoned boot no longer touches the progress of the one that replaced it", async () => {
    state.hangInstantiate = true;
    const { createDuckDbRunner } = await import("../data/duckdb");
    const abort = new AbortController();
    const old = createDuckDbRunner("/", BROWSER, abort.signal);
    abort.abort();
    expect(bootProgress()).toBeNull(); // nothing is loading any more
    setBootProgress({ step: "engine", loaded: 1, total: 2 });
    state.workers[0].dispatchEvent(new ErrorEvent("error", { message: "network error" }));
    await expect(old).rejects.toThrow();
    expect(bootProgress()).toEqual({ step: "engine", loaded: 1, total: 2 });
  });

  it("terminates the worker when init fails", async () => {
    state.failInstantiate = true;
    const { createDuckDbRunner } = await import("../data/duckdb");
    await expect(createDuckDbRunner("/")).rejects.toThrow(/instantiate/);
    expect(state.terminated).toBe(1);
  });

  // duckdb-wasm never answers when the engine's own download is cut: the page
  // waited for ever. The worker says so, the boot fails, the UI can tell.
  it("fails when the engine cannot be downloaded, instead of waiting for ever", async () => {
    state.hangInstantiate = true;
    const { createDuckDbRunner } = await import("../data/duckdb");
    const boot = createDuckDbRunner("/", BROWSER);
    await vi.waitFor(() => expect(state.workers).toHaveLength(1));
    state.workers[0].dispatchEvent(new ErrorEvent("error", { message: "Uncaught TypeError: network error" }));
    await expect(boot).rejects.toThrow(/network error/);
    expect(state.terminated).toBe(1);
  });

  it("has the worker report a promise nobody handles", async () => {
    const { createDuckDbRunner } = await import("../data/duckdb");
    await createDuckDbRunner("/", BROWSER);
    const [blob] = vi.mocked(URL.createObjectURL).mock.calls[0] as [Blob];
    const source = await new Promise<string>((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.readAsText(blob);
    });
    const listeners: ((e: unknown) => void)[] = [];
    const imported: string[] = [];
    let later = () => {};
    new Function("addEventListener", "setTimeout", "importScripts", source)(
      (type: string, listener: (e: unknown) => void) => type === "unhandledrejection" && listeners.push(listener),
      (run: () => void) => (later = run),
      (url: string) => imported.push(url),
    );
    listeners[0]({ reason: new TypeError("network error") });
    expect(later).toThrow(/network error/);
    // a blob worker has no address of its own to resolve a relative one
    expect(imported[0]).toMatch(/^http:/);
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
