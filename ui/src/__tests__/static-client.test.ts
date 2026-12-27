// The static (DuckDB-WASM) data client behind the hosted screener: same
// contract as the FastAPI client — same response shapes, same DslApiError
// detail — over an injected query runner (no wasm in jsdom) and static JSON.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { createStaticClient, historyShard } from "../data/static-client";
import type { QueryRunner } from "../data/static-client";
import { DslApiError } from "../data/types";

// name → DuckDB column type, as DESCRIBE reports them
const SCHEMA: Record<string, string> = {
  symbol: "VARCHAR", name: "VARCHAR", country: "VARCHAR", sector: "VARCHAR",
  piotroski_f: "BIGINT", altman_z: "DOUBLE", period: "VARCHAR",
};
const WHITELIST = Object.keys(SCHEMA);

const ROWS = [
  { symbol: "AIR.PA", name: "Airbus, SAS", country: "FR", sector: "Industrials", piotroski_f: 8n },
  { symbol: "SAP.DE", name: "SAP", country: "DE", sector: "Tech", piotroski_f: 7 },
];

const PROFILE = { symbol: "AIR.PA", name: "Airbus", country: "FR", region: "europe", sector: "Industrials" };

function scriptedRunner() {
  const calls: { sql: string; params: unknown[]; files: string[] }[] = [];
  const runner: QueryRunner = {
    async query(sql: string, params: unknown[] = [], files: string[] = []) {
      calls.push({ sql, params, files });
      if (sql === "DESCRIBE universe") {
        return ["symbol", "name", "country", "sector", "primary_listing", "cap_rank_global"].map((c) => ({ column_name: c }));
      }
      if (sql.startsWith("DESCRIBE")) {
        return WHITELIST.map((c) => ({ column_name: c, column_type: SCHEMA[c] }));
      }
      // rows + total in ONE query (count(*) OVER ()), the page's every row
      // carries the full match count
      if (sql.includes("count(*) OVER ()")) return ROWS.map((r) => ({ ...r, __total: 2n }));
      if (sql.includes("count(*)")) return [{ total: 2n }];
      if (sql.includes("history-ab-") || sql.includes("'snapshot.parquet'")) {
        return params[0] === "AIR.PA" ? [{ symbol: "AIR.PA", period: "2025", piotroski_f: 8 }] : [];
      }
      if (sql.includes("ILIKE")) {
        return [{ symbol: "AIR.PA", name: "Airbus", country: "FR", sector: "Industrials" }];
      }
      if (sql.includes("FROM universe")) {
        return params[0] === "AIR.PA" || params[0] === "NOFIN.PA" ? [PROFILE] : [];
      }
      if (sql.includes("prices-00.parquet")) {
        return params[0] === "AIR.PA"
          ? [
              { date: "2026-03-02", open: 100, high: 101, low: 99, close: 100.5,
                adj_close: 100.4, volume: 1000n, source: "yfinance" },
            ]
          : [];
      }
      return ROWS;
    },
  };
  return { runner, calls };
}

function stubFetch(files: Record<string, unknown>) {
  const impl = vi.fn(async (url: string) => {
    const name = String(url).split("/").pop() ?? "";
    if (name in files) return { ok: true, status: 200, json: async () => files[name] };
    return { ok: false, status: 404, json: async () => ({}) };
  });
  return impl as unknown as typeof fetch;
}

const PRICES_BLOCK = {
  symbols: 1, bars: 1, window_days: 400, max_date: "2026-03-02",
  shards: [{ file: "prices-00.parquet", rows: 1, bytes: 512, min_symbol: "AIR.PA", max_symbol: "AIR.PA" }],
};
const BROWSER = {
  latest: "latest-ab.parquet",
  columns: WHITELIST,
  universe: "universe-cd.parquet",
  history: { prefix: "history-ab-", first_symbols: ["0001.HK", "AIR.PA", "NVDA"] },
};
const FILES = {
  "manifest.json": { schema: 2, generated_at: 1e9, snapshot_symbols: 2, prices: PRICES_BLOCK, browser: BROWSER },
  "presets.json": [{ id: "quality", name: "Quality", description: "d", dsl: "piotroski_f >= 7" }],
  "status.json": { universe: 8, snapshot: true, ingest: { coverage_pct: 1.2 } },
  "providers.json": [{ id: "yfinance", kind: "keyless", key_env_var: null, enabled: true }],
};

function makeClient(runner: QueryRunner, files: Record<string, unknown> = FILES) {
  return createStaticClient({ runner: async () => runner, fetchImpl: stubFetch(files), baseUrl: "/" });
}

beforeEach(() => vi.restoreAllMocks());

describe("static client — screen", () => {
  it("compiles the DSL locally, binds params, paginates, normalizes BigInt", async () => {
    const { runner, calls } = scriptedRunner();
    const client = makeClient(runner);
    const result = await client.screen("piotroski_f >= 7", null, 1, 500);

    expect(result.total).toBe(2);
    expect(result.page).toBe(1);
    expect(typeof result.tookMs).toBe("number");
    expect(result.rows[0].piotroski_f).toBe(8); // BigInt → number
    const select = calls.find((c) => c.sql.includes("FROM snapshot_latest WHERE"));
    expect(select?.sql).toContain('"piotroski_f" >= ?');
    expect(select?.sql).toContain("LIMIT 500 OFFSET 0");
    expect(select?.params).toEqual([7]);
  });

  it("applies page/page_size like the server (offset = (page-1)*size)", async () => {
    const { runner, calls } = scriptedRunner();
    const client = makeClient(runner);
    await client.screen("piotroski_f >= 7", null, 3, 100);
    const select = calls.find((c) => c.sql.includes("FROM snapshot_latest WHERE"));
    expect(select?.sql).toContain("LIMIT 100 OFFSET 200");
  });

  it("screens the full snapshot when the query is blank — no filter", async () => {
    const { runner, calls } = scriptedRunner();
    const result = await makeClient(runner).screen("   ", null, 1, 500);
    expect(result.total).toBe(2);
    expect(result.rows).toHaveLength(2);
    const select = calls.find((c) => c.sql.includes("FROM snapshot_latest WHERE"));
    expect(select?.sql).toContain("WHERE TRUE");
    expect(select?.params).toEqual([]);
  });

  it("throws the same DslApiError detail shape as the API", async () => {
    const { runner } = scriptedRunner();
    const client = makeClient(runner);
    const err = await client.screen("piotroski > 7", null, 1, 500).then(
      () => null,
      (e) => e,
    );
    expect(err).toBeInstanceOf(DslApiError);
    expect(err.detail.error).toContain("unknown field 'piotroski'");
    expect(err.detail.position).toBe(0);
    expect(err.detail.hint).toBe("did you mean 'piotroski_f'?");
  });

  it("rejects a literal of the wrong type as a DslApiError, never a DuckDB error", async () => {
    const { runner, calls } = scriptedRunner();
    const client = makeClient(runner);
    const err = await client.screen("sector = 5", null, 1, 500).then(
      () => null,
      (e) => e,
    );
    expect(err).toBeInstanceOf(DslApiError);
    expect(err.detail.error).toBe("'sector' is a text field at position 0 — compare it to a quoted string, e.g. sector = 'value'");
    expect(calls.some((c) => c.sql.includes("FROM snapshot_latest WHERE"))).toBe(false);
  });

  it("pages in a deterministic order: symbol breaks every tie", async () => {
    const { runner, calls } = scriptedRunner();
    await makeClient(runner).screen("piotroski_f >= 7", "-piotroski_f", 1, 500);
    const select = calls.find((c) => c.sql.includes("FROM snapshot_latest WHERE"));
    expect(select?.sql).toContain('ORDER BY "piotroski_f" DESC, "symbol" ASC');
  });
});

describe("static client — the table the page opens on", () => {
  const FIRST = {
    sort: "-piotroski_f", page_size: 500, total: 43_485,
    columns: ["symbol", "name", "piotroski_f"], rows: [["AIR.PA", "Airbus", 8], ["SAP.DE", "SAP", null]],
  };
  const files = {
    ...FILES,
    "manifest.json": { ...FILES["manifest.json"], browser: { ...BROWSER, first: "first-ab.json" } },
    "first-ab.json": FIRST,
  };
  const columns = ["symbol", "piotroski_f"];

  it("comes ready made, without the engine", async () => {
    const { runner, calls } = scriptedRunner();
    const result = await makeClient(runner, files).screen("", "-piotroski_f", 1, 500, columns, true);
    expect(result).toMatchObject({ total: 43_485, page: 1, listings: "main" });
    expect(result.rows).toEqual([
      { symbol: "AIR.PA", name: "Airbus", piotroski_f: 8 },
      { symbol: "SAP.DE", name: "SAP", piotroski_f: null },
    ]);
    expect(calls).toEqual([]);
  });

  it("is the answer to that screen only: the engine runs any other", async () => {
    type Screen = Parameters<ReturnType<typeof makeClient>["screen"]>;
    const others: Screen[] = [
      ["piotroski_f >= 7", "-piotroski_f", 1, 500, columns, true],
      ["", "piotroski_f", 1, 500, columns, true],
      ["", "-piotroski_f", 2, 500, columns, true],
      ["", "-piotroski_f", 1, 100, columns, true],
      ["", "-piotroski_f", 1, 500, [...columns, "altman_z"], true],
      ["", "-piotroski_f", 1, 500, undefined, true],
      ["", "-piotroski_f", 1, 500, columns, false],
    ];
    for (const other of others) {
      const { runner } = scriptedRunner();
      expect((await makeClient(runner, files).screen(...other)).total).toBe(2);
    }
  });

  it("falls back to the engine when the file does not come", async () => {
    const { "first-ab.json": _gone, ...rest } = files;
    const { runner } = scriptedRunner();
    expect((await makeClient(runner, rest).screen("", "-piotroski_f", 1, 500, columns, true)).total).toBe(2);
  });
});

describe("static client — company / search", () => {
  it("returns profile + periods DESC for a crawled symbol", async () => {
    const { runner, calls } = scriptedRunner();
    const client = makeClient(runner);
    const detail = await client.company("AIR.PA");
    expect(detail?.profile.symbol).toBe("AIR.PA");
    expect(detail?.periods).toHaveLength(1);
    const periods = calls.find((c) => c.sql.includes("history-ab-"));
    expect(periods?.sql).toContain("ORDER BY period DESC");
    expect(periods?.params).toEqual(["AIR.PA"]);
    // one shard of the history, never the complete snapshot
    expect(periods?.files).toEqual(["history-ab-001.parquet"]);
    expect(periods?.sql).toContain("read_parquet('history-ab-001.parquet')");
  });

  it("finds the shard of any symbol from the first symbol of each", () => {
    const shard = (symbol: string) => historyShard(BROWSER.history, symbol);
    expect(shard("0001.HK")).toBe("history-ab-000.parquet");
    expect(shard("AAPL")).toBe("history-ab-000.parquet");
    expect(shard("AIR.PA")).toBe("history-ab-001.parquet");
    expect(shard("NVD")).toBe("history-ab-001.parquet");
    expect(shard("ZZZ")).toBe("history-ab-002.parquet");
    expect(shard("0000.HK")).toBeNull(); // before every shard: no history
  });

  it("reads the complete snapshot on a dataset without history shards", async () => {
    const { runner, calls } = scriptedRunner();
    const { browser: _none, ...older } = FILES["manifest.json"];
    const detail = await makeClient(runner, { ...FILES, "manifest.json": older }).company("AIR.PA");
    expect(detail?.periods).toHaveLength(1);
    expect(calls.find((c) => c.sql.includes("ORDER BY period DESC"))?.files).toEqual(["snapshot.parquet"]);
  });

  it("reads one company's history over HTTP once, not on every drawer open", async () => {
    // the shard is read again for every symbol, never held: the answer for a
    // symbol is kept instead — the dataset does not change under a page
    const { runner, calls } = scriptedRunner();
    const client = makeClient(runner);
    const first = await client.company("AIR.PA");
    const again = await client.company("AIR.PA");
    expect(again).toEqual(first);
    expect(calls.filter((c) => c.sql.includes("history-ab-"))).toHaveLength(1);
  });

  it("a network blip on the manifest never keeps a company « not found »", async () => {
    // a deep link opened during a blip: the manifest fetch throws, company()
    // must say so (a null reads as "this company does not exist"), and must
    // work once the network is back
    const { runner } = scriptedRunner();
    const ok = stubFetch(FILES);
    let blip = true;
    const flaky = vi.fn(async (url: string) => {
      if (blip) throw new TypeError("network down");
      return ok(url);
    }) as unknown as typeof fetch;
    const client = createStaticClient({ runner: async () => runner, fetchImpl: flaky, baseUrl: "/" });
    await expect(client.company("AIR.PA")).rejects.toMatchObject({ kind: "network" });
    await expect(client.screen("", null, 1, 10)).rejects.toMatchObject({ kind: "network" });
    blip = false;
    expect((await client.company("AIR.PA"))?.profile.symbol).toBe("AIR.PA");
  });

  it("returns empty periods for a universe-only symbol and null for unknown", async () => {
    const { runner } = scriptedRunner();
    const client = makeClient(runner);
    const universeOnly = await client.company("NOFIN.PA");
    expect(universeOnly?.periods).toEqual([]);
    expect(await client.company("NOPE")).toBeNull();
  });

  it("searches the universe by symbol/name substring", async () => {
    const { runner, calls } = scriptedRunner();
    const client = makeClient(runner);
    const hits = await client.search("air");
    expect(hits).toEqual([{ symbol: "AIR.PA", name: "Airbus", country: "FR", sector: "Industrials" }]);
    const search = calls.find((c) => c.sql.includes("ILIKE"));
    expect(search?.params).toEqual(["%air%", "%air%", "air", 20]);
    // the searched columns are read when somebody searches, not at boot
    expect(calls.map((c) => c.sql.split(" AS ")[0]).filter((sql) => !sql.startsWith("DESCRIBE"))).toEqual([
      "CREATE TEMP TABLE IF NOT EXISTS search_names",
      search?.sql,
    ]);
  });

  it("orders the hits by symbol typed in full, then by main listing, then by symbol", async () => {
    const { runner, calls } = scriptedRunner();
    await makeClient(runner).search("mc.pa");
    const [create, search] = calls.filter((c) => c.sql.includes("search_names"));
    expect(create.sql).toContain("ORDER BY coalesce(primary_listing, FALSE) DESC, cap_rank_global NULLS LAST, symbol");
    expect(search.sql).toContain("ORDER BY upper(symbol) = upper(?) DESC, listing_rank, symbol LIMIT ?");
    // a universe older than the cap census has none of these columns, whether
    // or not the export has browser files
    const older = scriptedRunner();
    const plain: QueryRunner = {
      query: async (sql, ...rest) =>
        sql === "DESCRIBE universe" ? [{ column_name: "symbol" }] : older.runner.query(sql, ...rest),
    };
    await makeClient(plain).search("mc.pa");
    expect(older.calls.find((c) => c.sql.includes("CREATE TEMP TABLE"))?.sql).toContain("ORDER BY symbol) AS listing_rank");
  });

  it("takes the main listing from the snapshot when it says which one it is", async () => {
    // primary_listing is one per ISIN and can be a line over the counter:
    // "airbus" gave EADSF before AIR.PA
    const { runner, calls } = scriptedRunner();
    const described: typeof runner = {
      ...runner,
      query: async (sql, ...rest) => {
        const rows = await runner.query(sql, ...rest);
        return sql === "DESCRIBE snapshot_latest" ? [...rows, { column_name: "main_listing", column_type: "BOOLEAN" }] : rows;
      },
    };
    await makeClient(described).search("airbus");
    expect(calls.find((c) => c.sql.includes("CREATE TEMP TABLE"))?.sql).toContain(
      "ORDER BY symbol IN (SELECT symbol FROM snapshot_latest WHERE main_listing) DESC, coalesce(primary_listing, FALSE) DESC",
    );
  });

  it("searches a literal substring: % and _ are not wildcards (the API's rule)", async () => {
    const { runner, calls } = scriptedRunner();
    await makeClient(runner).search("BRK_B 100%");
    const search = calls.find((c) => c.sql.includes("ILIKE"));
    expect(search?.sql).toContain("ESCAPE '\\'");
    expect(search?.params).toEqual(["%BRK\\_B 100\\%%", "%BRK\\_B 100\\%%", "BRK_B 100%", 20]);
  });
});

describe("static client — CSV export", () => {
  it("exports the full result set as a Blob with the selected columns, quoted", async () => {
    const { runner, calls } = scriptedRunner();
    const client = makeClient(runner);
    const result = await client.exportCsv("piotroski_f >= 7", null, ["symbol", "name"]);
    expect("blob" in result).toBe(true);
    if (!("blob" in result)) throw new Error("expected blob");
    expect(result.filename).toBe("crible-screen.csv");
    // jsdom's Blob has no .text() — read through FileReader instead
    const text = await new Promise<string>((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.readAsText(result.blob);
    });
    expect(text.split("\n")[0]).toBe("symbol,name");
    expect(text).toContain('"Airbus, SAS"'); // comma → quoted
    const select = calls.find((c) => c.sql.includes("FROM snapshot_latest WHERE"));
    expect(select?.sql).toContain("LIMIT 10000");
    expect(result.truncatedFrom).toBeUndefined(); // every match is in the file
  });

  it("says when the export stopped at the row cap", async () => {
    const { runner } = scriptedRunner();
    const capped: QueryRunner = {
      async query(sql, params) {
        const rows = await runner.query(sql, params);
        return sql.includes("count(*) OVER ()") ? rows.map((r) => ({ ...r, __total: 25_000n })) : rows;
      },
    };
    const result = await makeClient(capped).exportCsv("", null, ["symbol"]);
    expect(result.truncatedFrom).toBe(25_000);
  });
});

describe("static client — fields", () => {
  it("derives the query builder field list from one DESCRIBE (types included)", async () => {
    const { runner, calls } = scriptedRunner();
    const client = makeClient(runner);
    const fields = await client.fields();
    const byName = Object.fromEntries(fields.map((f) => [f.name, f.type]));
    expect(byName.symbol).toBe("string");
    expect(byName.piotroski_f).toBe("number");
    expect(byName.altman_z).toBe("number");
    // the whitelist reuses the same DESCRIBE — screens don't re-describe
    await client.screen("piotroski_f >= 7", null, 1, 10);
    expect(calls.filter((c) => c.sql.startsWith("DESCRIBE"))).toHaveLength(1);
  });

  it("returns no fields while the dataset is not published yet", async () => {
    const { runner } = scriptedRunner();
    const client = makeClient(runner, {}); // every fetch 404s
    expect(await client.fields()).toEqual([]);
  });
});

describe("static client — prices", () => {
  it("queries the one shard that can hold the symbol and normalizes BigInt volume", async () => {
    const { runner, calls } = scriptedRunner();
    const client = makeClient(runner);
    const bars = await client.prices("AIR.PA");
    expect(bars).toEqual([
      { date: "2026-03-02", open: 100, high: 101, low: 99, close: 100.5,
        adj_close: 100.4, volume: 1000, source: "yfinance" },
    ]);
    const query = calls.find((c) => c.sql.includes("prices-00.parquet"));
    expect(query?.sql).toContain("ORDER BY date");
    expect(query?.params).toEqual(["AIR.PA"]);
  });

  it("returns [] for a symbol with no series", async () => {
    const { runner } = scriptedRunner();
    const client = makeClient(runner);
    expect(await client.prices("NOPE")).toEqual([]);
  });

  it("returns [] when the manifest carries no prices block", async () => {
    const { runner, calls } = scriptedRunner();
    const noPrices = { ...FILES, "manifest.json": { schema: 2, generated_at: 1e9, snapshot_symbols: 2, prices: null } };
    const client = makeClient(runner, noPrices);
    expect(await client.prices("AIR.PA")).toEqual([]);
    expect(calls.find((c) => c.sql.includes("prices-00.parquet"))).toBeUndefined();
  });
});

describe("static client — JSON surfaces", () => {
  it("serves presets/status/providers from the exported files", async () => {
    const { runner } = scriptedRunner();
    const client = makeClient(runner);
    expect((await client.presets())[0].id).toBe("quality");
    expect((await client.status()).universe).toBe(8);
    expect((await client.providers())[0].id).toBe("yfinance");
  });

  it("degrades gracefully when the dataset is not published yet", async () => {
    const { runner } = scriptedRunner();
    const client = makeClient(runner, {}); // every fetch 404s
    const status = await client.status();
    expect(status.snapshot).toBe(false);
    const result = await client.screen("piotroski_f >= 7", null, 1, 500);
    expect(result.rows).toEqual([]);
    expect(result.total).toBe(0);
    expect(result.hint).toContain("not published yet");
    expect(await client.presets()).toEqual([]);
    expect(await client.company("AIR.PA")).toBeNull();
    expect(await client.search("air")).toEqual([]);
  });
});

describe("static client — one query per screen", () => {
  it("reads rows and the total in a single query (count(*) OVER ())", async () => {
    const { runner, calls } = scriptedRunner();
    const client = makeClient(runner);
    await client.fields(); // the one DESCRIBE is shared — not part of a screen
    calls.length = 0;
    const result = await client.screen("piotroski_f >= 7", null, 1, 500);
    expect(calls).toHaveLength(1);
    expect(calls[0].sql).toContain("count(*) OVER ()");
    expect(result.total).toBe(2);
    expect(result.rows[0]).not.toHaveProperty("__total"); // never leaks to the grid
  });

  it("selects only the requested columns (+ symbol), never SELECT *", async () => {
    const { runner, calls } = scriptedRunner();
    const client = makeClient(runner);
    await client.screen("piotroski_f >= 7", null, 1, 500, ["name", "piotroski_f", "bogus"]);
    const select = calls.find((c) => c.sql.includes("FROM snapshot_latest WHERE"));
    expect(select?.sql).not.toContain("SELECT *");
    expect(select?.sql).toContain('SELECT "symbol", "name", "piotroski_f",');
    expect(select?.sql).not.toContain("bogus"); // whitelist-filtered
  });

  it("counts every clause of the zero-result funnel in ONE aggregate query", async () => {
    const calls: { sql: string; params: unknown[] }[] = [];
    const runner: QueryRunner = {
      async query(sql, params = []) {
        calls.push({ sql, params });
        if (sql.startsWith("DESCRIBE")) {
          return WHITELIST.map((c) => ({ column_name: c, column_type: SCHEMA[c] }));
        }
        return [{ alone_0: 549n, cumulative_0: 549n, alone_1: 333n, cumulative_1: 105n, alone_2: 126n, cumulative_2: 0n }];
      },
    };
    const client = makeClient(runner);
    const counts = await client.funnel(["piotroski_f >= 7", "altman_z > 2.99", "country = 'FR'"]);
    expect(counts).toEqual([
      { clause: "piotroski_f >= 7", alone: 549, cumulative: 549 },
      { clause: "altman_z > 2.99", alone: 333, cumulative: 105 },
      { clause: "country = 'FR'", alone: 126, cumulative: 0 },
    ]);
    const aggregates = calls.filter((c) => !c.sql.startsWith("DESCRIBE"));
    expect(aggregates).toHaveLength(1);
    expect(aggregates[0].sql.match(/count_if\(/g)).toHaveLength(6);
    // placeholders bind in textual order: clause params repeat per use
    expect(aggregates[0].params).toEqual([7, 7, 2.99, 7, 2.99, "FR", 7, 2.99, "FR"]);
  });
});

describe("static client — a dataset redeployed under an open page", () => {
  // what duckdb-wasm raises for a file that is a 404
  const gone = (file: string) =>
    new Error(`Invalid Error: Opening file '${file}' failed with error: Failed to open file`);
  const before = FILES["manifest.json"];
  const after = {
    ...before,
    prices: { ...PRICES_BLOCK, shards: [{ ...PRICES_BLOCK.shards[0], file: "prices-00-ef.parquet" }] },
    browser: { ...BROWSER, latest: "latest-ef.parquet", history: { prefix: "history-ef-", first_symbols: ["A"] } },
  };

  /** A site whose HTTP cache keeps answering with the old manifest. */
  function site() {
    const state = { deployed: false, inits: [] as (RequestInit | undefined)[] };
    const fetchImpl = (async (_url: string, init?: RequestInit) => {
      state.inits.push(init);
      const fresh = init?.cache === "no-cache";
      return { ok: true, status: 200, json: async () => (state.deployed && fresh ? after : before) };
    }) as unknown as typeof fetch;
    return { state, fetchImpl };
  }

  it("reads the new manifest past the cache and answers from the new files", async () => {
    // file names carry the content: after a deploy the old ones are a 404
    const { runner, calls } = scriptedRunner();
    const { state, fetchImpl } = site();
    const redeployed: QueryRunner = {
      async query(sql, params, files) {
        const old = files?.find((f) => f.startsWith("history-ab-"));
        if (state.deployed && old) throw gone(old);
        if (sql.includes("history-ef-")) return [{ symbol: "AIR.PA", period: "2026" }];
        return runner.query(sql, params, files);
      },
    };
    const client = createStaticClient({ runner: async () => redeployed, fetchImpl, baseUrl: "/" });
    await client.screen("", null, 1, 10);
    state.deployed = true;
    const detail = await client.company("AIR.PA");
    expect(detail?.periods).toEqual([{ symbol: "AIR.PA", period: "2026" }]);
    expect(state.inits.map((i) => i?.cache)).toEqual([undefined, "no-cache"]);
    // the schema is read again too: the new dataset may have other columns
    await client.screen("", null, 1, 10);
    expect(calls.filter((c) => c.sql.startsWith("DESCRIBE"))).toHaveLength(2);
  });

  it("starts for a visitor whose cached manifest names files that are gone", async () => {
    const { runner } = scriptedRunner();
    const { state, fetchImpl } = site();
    state.deployed = true;
    let boots = 0;
    const client = createStaticClient({
      runner: async () => {
        boots += 1;
        if (boots === 1) throw gone("latest-ab.parquet");
        return runner;
      },
      fetchImpl,
      baseUrl: "/",
    });
    expect((await client.screen("piotroski_f >= 7", null, 1, 10)).total).toBe(2);
    expect((await client.manifest())?.browser?.latest).toBe("latest-ef.parquet");
    expect(state.inits.map((i) => i?.cache)).toEqual([undefined, "no-cache"]);
  });

  it("reads the prices from the shard of the new dataset", async () => {
    const { runner } = scriptedRunner();
    const { state, fetchImpl } = site();
    const redeployed: QueryRunner = {
      async query(sql, params, files) {
        if (state.deployed && files?.includes("prices-00.parquet")) throw gone("prices-00.parquet");
        if (files?.includes("prices-00-ef.parquet")) return [{ date: "2026-12-22", close: 2 }];
        return runner.query(sql, params, files);
      },
    };
    const client = createStaticClient({ runner: async () => redeployed, fetchImpl, baseUrl: "/" });
    await client.screen("", null, 1, 10);
    state.deployed = true;
    expect(await client.prices("AIR.PA")).toEqual([{ date: "2026-12-22", close: 2 }]);
  });
});

describe("static client — failures are not cached", () => {
  it("a runner that failed to boot is retried on the next call", async () => {
    const { runner } = scriptedRunner();
    let attempts = 0;
    const client = createStaticClient({
      runner: async () => {
        attempts += 1;
        if (attempts === 1) throw new Error("wasm fetch failed");
        return runner;
      },
      fetchImpl: stubFetch(FILES),
      baseUrl: "/",
    });
    await expect(client.screen("piotroski_f >= 7", null, 1, 10)).rejects.toThrow(/wasm/);
    expect((await client.screen("piotroski_f >= 7", null, 1, 10)).total).toBe(2);
  });

  it("a DESCRIBE that failed is retried", async () => {
    const { runner } = scriptedRunner();
    let describes = 0;
    const flaky: QueryRunner = {
      async query(sql, params) {
        if (sql.startsWith("DESCRIBE") && ++describes <= 2) throw new Error("range request failed");
        return runner.query(sql, params);
      },
    };
    const client = makeClient(flaky);
    await expect(client.fields()).rejects.toThrow(/range request/);
    expect((await client.fields()).length).toBe(WHITELIST.length);
  });

  it("a network blip on manifest.json is not a permanent 'not published yet'", async () => {
    const { runner } = scriptedRunner();
    const files = stubFetch(FILES);
    let first = true;
    const fetchImpl = (async (url: string) => {
      if (first) {
        first = false;
        throw new TypeError("network down");
      }
      return files(url);
    }) as unknown as typeof fetch;
    const client = createStaticClient({ runner: async () => runner, fetchImpl, baseUrl: "/" });
    // null means "not published", the banner would say so: a blip is an error
    await expect(client.manifest()).rejects.toMatchObject({ kind: "network" });
    expect(await client.manifest()).not.toBeNull();
  });

  it("a manifest answered 503 is an outage, never 'not published yet'", async () => {
    const { runner } = scriptedRunner();
    const files = stubFetch(FILES);
    const answers = [503];
    const fetchImpl = vi.fn(async (url: string) => {
      const status = answers.shift();
      return status ? { ok: false, status, json: async () => ({}) } : files(url);
    });
    const client = createStaticClient({
      runner: async () => runner,
      fetchImpl: fetchImpl as unknown as typeof fetch,
      baseUrl: "/",
    });
    await expect(client.screen("piotroski_f >= 7", null, 1, 10)).rejects.toMatchObject({
      kind: "network",
      message: expect.stringContaining("HTTP 503"),
    });
    const second = await client.screen("piotroski_f >= 7", null, 1, 10);
    expect(second.total).toBe(2);
    expect(second.hint ?? "").not.toContain("not published yet");
    expect(fetchImpl).toHaveBeenCalledTimes(2);
  });

  it("presets, status and providers say an outage instead of an empty answer", async () => {
    const { runner } = scriptedRunner();
    const fetchImpl = (async () => ({ ok: false, status: 503, json: async () => ({}) })) as unknown as typeof fetch;
    const client = createStaticClient({ runner: async () => runner, fetchImpl, baseUrl: "/" });
    for (const ask of [client.presets, client.status, client.providers]) {
      await expect(ask()).rejects.toMatchObject({ kind: "network" });
    }
  });
});

describe("static client — CSV export hardening", () => {
  it("quotes \\r and neutralises formula-leading string cells", async () => {
    const runner: QueryRunner = {
      async query(sql) {
        if (sql.startsWith("DESCRIBE")) {
          return WHITELIST.map((c) => ({ column_name: c, column_type: SCHEMA[c] }));
        }
        return [
          { symbol: "EVIL", name: '=HYPERLINK("http://x")', country: "a\rb", sector: "@SUM(A1)", piotroski_f: -3, __total: 3n },
          { symbol: "+X", name: "-minus", country: "FR", sector: "Tech", piotroski_f: 5, __total: 3n },
        ];
      },
    };
    const result = await makeClient(runner).exportCsv("", null, ["symbol", "name", "country", "sector", "piotroski_f"]);
    if (!("blob" in result)) throw new Error("expected blob");
    const text = await new Promise<string>((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.readAsText(result.blob);
    });
    const [, evil, plus] = text.split("\n");
    expect(evil).toBe(`EVIL,"'=HYPERLINK(""http://x"")","a\rb",'@SUM(A1),-3`); // numbers stay numbers
    expect(plus).toBe("'+X,'-minus,FR,Tech,5");
  });
});
