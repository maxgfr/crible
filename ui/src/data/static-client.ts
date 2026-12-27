// The static data client behind the hosted screener: the SAME DataClient
// contract as api-client, but the DSL compiles in the browser (ui/src/dsl —
// golden-locked to the Python compiler) and queries run in DuckDB-WASM over
// the published Parquet artifacts. JSON surfaces (presets/status/providers/
// manifest) are plain files exported by `crible export-site`.

import { compileQuery, compileSort, fieldKind } from "../dsl/compiler";
import { DslError, parse } from "../dsl/parser";
import { superviseEngine, type Boot } from "./engine";
import {
  DslApiError,
  EngineError,
  type BrowserFiles,
  type CompanyDetail,
  type CsvExport,
  type DataClient,
  type SiteManifest,
  type FieldInfo,
  type FirstScreen,
  type FunnelCount,
  type PriceBar,
  type Preset,
  type ProviderInfo,
  type QueryRunner,
  type ScreenResponse,
  type SearchHit,
  type StatusResponse,
} from "./types";

export type { QueryRunner } from "./types";

export interface StaticClientOptions {
  runner?: Boot;
  fetchImpl?: typeof fetch;
  baseUrl?: string;
}

const MAX_LIMIT = 10_000; // mirrors crible.store.MAX_LIMIT
// companies kept per page session (the oldest drops first) — a few hundred kB
const COMPANY_CACHE_SIZE = 64;
const NOT_PUBLISHED_HINT =
  "dataset not published yet — the nightly refresh publishes the first snapshot";

function normalizeValue(value: unknown): unknown {
  if (typeof value === "bigint") return Number(value);
  return value;
}

function normalizeRow(row: Record<string, unknown>): Record<string, unknown> {
  return Object.fromEntries(Object.entries(row).map(([k, v]) => [k, normalizeValue(v)]));
}

// A company can have twenty listings, the main one of the largest comes
// first: the snapshot says which it is (primary_listing, one per ISIN, can be a
// line over the counter: EADSF before AIR.PA). A dataset can be older than any
// of these columns, and does without. The same order as crible/runtime.py
const searchSelect = (universe: Set<string>, main: boolean): string => {
  const order = [
    main && "symbol IN (SELECT symbol FROM snapshot_latest WHERE main_listing) DESC",
    universe.has("primary_listing") && "coalesce(primary_listing, FALSE) DESC",
    universe.has("cap_rank_global") && "cap_rank_global NULLS LAST",
    "symbol",
  ].filter(Boolean);
  return `SELECT symbol, name, country, sector, row_number() OVER (ORDER BY ${order.join(", ")}) AS listing_rank FROM universe`;
};

/** The one shard that can hold the symbol — the last whose first symbol is not
 * after it (compared as code points, the order the export sorted in). */
export function historyShard(history: BrowserFiles["history"], symbol: string): string | null {
  let index = -1;
  while (index + 1 < history.first_symbols.length && history.first_symbols[index + 1] <= symbol) index += 1;
  return index < 0 ? null : `${history.prefix}${String(index).padStart(3, "0")}.parquet`;
}

// the window column carrying the full match count on every page row
const TOTAL_COLUMN = "__total";

function csvCell(value: unknown): string {
  if (value === null || value === undefined) return "";
  let text = String(value);
  // company names are third-party text: a leading = + - @ would run as a
  // spreadsheet formula — neutralise it (numbers stay numbers)
  if (typeof value === "string" && /^[=+\-@]/.test(text)) text = `'${text}`;
  return /[",\r\n]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text;
}

// a cached promise must never cache a FAILURE: reset on rejection so the
// next call retries (a wasm/network blip is not fatal for the page's life)
function retryable<T>(make: () => Promise<T>): (() => Promise<T>) & { forget(): void } {
  let cached: Promise<T> | null = null;
  const get = () => {
    if (cached) return cached;
    const mine: Promise<T> = make().catch((err: unknown) => {
      if (cached === mine) cached = null;
      throw err;
    });
    return (cached = mine);
  };
  return Object.assign(get, {
    forget() {
      cached = null;
    },
  });
}

export function createStaticClient(options: StaticClientOptions = {}): DataClient {
  const base = options.baseUrl ?? import.meta.env.BASE_URL;
  const fetchImpl = options.fetchImpl ?? fetch.bind(globalThis);

  // only a 404 says that a file is not published: any other status is an
  // outage, as a network error is
  const read = async <T>(response: Response): Promise<T | null> => {
    if (response.ok) return (await response.json()) as T;
    if (response.status === 404) return null;
    throw new Error(`HTTP ${response.status}`);
  };

  // a 404 is a real "not published yet" (cached); an outage is not —
  // it rejects, and is retried next call
  let init: RequestInit | undefined;
  const loadManifest = retryable(() =>
    fetchImpl(`${base}data/manifest.json`, init).then((r) => read<SiteManifest>(r)),
  );
  // a manifest that could not be read says nothing about the dataset: that is
  // a network failure to show, never "not published" nor "no match"
  const manifest = async (): Promise<SiteManifest | null> => {
    try {
      return await loadManifest();
    } catch (err) {
      throw new EngineError("network", `manifest.json: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const boot: Boot =
    options.runner ??
    (async (signal) => {
      const [m, { createDuckDbRunner }] = await Promise.all([loadManifest(), import("./duckdb")]);
      return createDuckDbRunner(base, m?.browser, signal);
    });

  // The engine may be gone because the dataset was redeployed under the page
  // (its file names are gone): ask for the manifest again, past the HTTP
  // cache, and forget what was read from the old one.
  const engine = superviseEngine(boot, () => {
    init = { cache: "no-cache" };
    loadManifest.forget();
    schema.forget();
    loadFirst.forget();
    companies.clear();
  });

  // one DESCRIBE feeds both the DSL whitelist and the query builder's field
  // list — the two can never drift from the published schema
  const schema = retryable(async () => {
    const rows = await engine.query("DESCRIBE snapshot_latest");
    return rows.map((row) => ({ name: String(row.column_name), kind: fieldKind(String(row.column_type ?? "")) }));
  });
  const describe = async () =>
    (await schema()).map((f) => ({
      name: f.name,
      type: f.kind === "string" || f.kind === "boolean" ? f.kind : ("number" as const),
    }));

  const whitelist = async (): Promise<Set<string>> => new Set((await schema()).map((f) => f.name));
  // field → kind: the compiler rejects a literal of the wrong type (422 parity)
  const fieldTypes = async (): Promise<Record<string, string>> =>
    Object.fromEntries((await schema()).map((f) => [f.name, f.kind]));

  const published = async (): Promise<boolean> => (await manifest()) !== null;

  const json = async <T>(name: string, fallback: T): Promise<T> => {
    try {
      return (await read<T>(await fetchImpl(`${base}data/${name}`))) ?? fallback;
    } catch (err) {
      throw new EngineError("network", `${name}: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  // blank query = no filter (the grammar itself rejects empty input)
  const compileWhere = (
    query: string,
    fields: Set<string>,
    types: Record<string, string>,
  ): [string, (number | string)[]] => (query.trim() ? compileQuery(parse(query), fields, types) : ["TRUE", []]);

  // a dataset older than the column has nothing to tell the listings apart by
  const listed = (mainOnly: boolean | undefined, fields: Set<string>): string =>
    mainOnly && fields.has("main_listing") ? "main_listing" : "";

  // the exact 422 detail the FastAPI handler produces
  const asApiError = (err: unknown): unknown =>
    err instanceof DslError
      ? new DslApiError({ error: err.message, position: err.position, hint: err.hint })
      : err;

  const runScreen = async (
    query: string,
    sort: string | null,
    limit: number,
    offset: number,
    columns?: string[],
    mainOnly?: boolean,
  ): Promise<{ rows: Record<string, unknown>[]; total: number; listings: "main" | "all" }> => {
    const fields = await whitelist();
    const types = await fieldTypes();
    try {
      const [filter, params] = compileWhere(query, fields, types);
      const main = listed(mainOnly, fields);
      const where = main ? `(${filter}) AND ${main}` : filter;
      const order = compileSort(sort, fields);
      // project only what the grid shows (+ symbol, the row identity) —
      // whitelisted identifiers only, so quoting them is safe
      const projection = columns
        ? [...new Set(["symbol", ...columns])]
            .filter((c) => fields.has(c))
            .map((c) => `"${c}"`)
            .join(", ")
        : "*";
      // rows + the full match count in ONE pass: the window runs before LIMIT
      const rows = await engine.query(
        `SELECT ${projection}, count(*) OVER () AS "${TOTAL_COLUMN}"` +
          ` FROM snapshot_latest WHERE ${where}${order} LIMIT ${limit} OFFSET ${offset}`,
        params,
      );
      let total = Number(rows[0]?.[TOTAL_COLUMN] ?? 0);
      if (rows.length === 0 && offset > 0) {
        // past the last page: no row carries the count — ask for it alone
        const counted = await engine.query(
          `SELECT count(*) AS total FROM snapshot_latest WHERE ${where}`,
          params,
        );
        total = Number(counted[0]?.total ?? 0);
      }
      const clean = rows.map((row) => {
        const { [TOTAL_COLUMN]: _total, ...rest } = row;
        return normalizeRow(rest);
      });
      return { rows: clean, total, listings: main ? "main" : "all" };
    } catch (err) {
      throw asApiError(err);
    }
  };

  // the zero-result funnel in ONE aggregate scan: a count_if per clause
  // alone and per cumulative prefix — instead of 2 screens per clause
  const runFunnel = async (clauses: string[], mainOnly?: boolean): Promise<FunnelCount[]> => {
    const fields = await whitelist();
    const types = await fieldTypes();
    try {
      const compiled = clauses.map((clause) => compileWhere(clause, fields, types));
      const selects: string[] = [];
      const params: (number | string)[] = [];
      compiled.forEach(([where, clauseParams], i) => {
        selects.push(`count_if(${where}) AS alone_${i}`);
        params.push(...clauseParams);
        const prefix = compiled.slice(0, i + 1);
        selects.push(
          `count_if(${prefix.map(([w]) => `(${w})`).join(" AND ")}) AS cumulative_${i}`,
        );
        for (const [, p] of prefix) params.push(...p);
      });
      const main = listed(mainOnly, fields);
      const [row] = await engine.query(
        `SELECT ${selects.join(", ")} FROM snapshot_latest${main && ` WHERE ${main}`}`,
        params,
      );
      const out: FunnelCount[] = [];
      for (let i = 0; i < clauses.length; i += 1) {
        const cumulative = Number(row?.[`cumulative_${i}`] ?? 0);
        out.push({ clause: clauses[i], alone: Number(row?.[`alone_${i}`] ?? 0), cumulative });
        if (cumulative === 0) break; // same shape as the API path
      }
      return out;
    } catch (err) {
      throw asApiError(err);
    }
  };

  // The table the page opens on is the same for everybody: it comes ready made,
  // and the engine (8 MB) loads behind it. Any doubt — another screen, an older
  // dataset, a file that does not come — and the engine answers.
  const loadFirst = retryable(async (): Promise<FirstScreen | null> => {
    const name = (await loadManifest())?.browser?.first;
    return name ? read<FirstScreen>(await fetchImpl(`${base}data/${name}`)) : null;
  });
  const firstScreen = async (
    query: string,
    sort: string | null,
    page: number,
    pageSize: number,
    columns?: string[],
    mainOnly?: boolean,
  ): Promise<{ rows: Record<string, unknown>[]; total: number; listings: "main" } | null> => {
    if (query.trim() || page !== 1 || !mainOnly || !columns?.length) return null;
    const first = await loadFirst().catch(() => null);
    if (!first || first.sort !== sort || first.page_size !== pageSize) return null;
    if (!columns.every((c) => first.columns.includes(c))) return null;
    const rows = first.rows.map((row) => Object.fromEntries(first.columns.map((c, i) => [c, row[i]])));
    return { rows, total: first.total, listings: "main" };
  };

  const companies = new Map<string, Promise<CompanyDetail | null>>();
  // the manifest check lives in company(), before the cache
  const loadCompany = async (symbol: string): Promise<CompanyDetail | null> => {
    const profiles = await engine.query("SELECT * FROM universe WHERE symbol = ?", [symbol]);
    const history = (await loadManifest())?.browser?.history;
    const file = history ? historyShard(history, symbol) : "snapshot.parquet";
    const periods = file
      ? await engine.query(
          `SELECT * FROM read_parquet('${file.replaceAll("'", "''")}') WHERE symbol = ? ORDER BY period DESC`,
          [symbol],
          [file],
        )
      : [];
    if (profiles.length === 0 && periods.length === 0) return null;
    const profile =
      profiles.length > 0
        ? normalizeRow(profiles[0])
        : Object.fromEntries(
            ["symbol", "name", "country", "region", "sector"].map((k) => [
              k,
              normalizeRow(periods[0])[k] ?? null,
            ]),
          );
    return { profile, periods: periods.map(normalizeRow) };
  };

  return {
    manifest,

    async screen(query, sort, page, pageSize, columns, mainOnly): Promise<ScreenResponse> {
      if (!(await published())) {
        const listings = mainOnly ? "main" : "all";
        return { rows: [], total: 0, page, tookMs: 0, hint: NOT_PUBLISHED_HINT, listings };
      }
      const started = performance.now();
      const limit = Math.min(pageSize, MAX_LIMIT);
      const { rows, total, listings } =
        (await firstScreen(query, sort, page, pageSize, columns, mainOnly)) ??
        (await engine.attempt(() => runScreen(query, sort, limit, (page - 1) * pageSize, columns, mainOnly)));
      const tookMs = Math.round((performance.now() - started) * 100) / 100;
      return { rows, total, page, tookMs, listings };
    },

    async funnel(clauses, mainOnly): Promise<FunnelCount[]> {
      if (clauses.length === 0 || !(await published())) return [];
      return engine.attempt(() => runFunnel(clauses, mainOnly));
    },

    async exportCsv(query, sort, columns, mainOnly): Promise<CsvExport> {
      const { rows, total } = await engine.attempt(() =>
        runScreen(query, sort, MAX_LIMIT, 0, columns?.length ? columns : undefined, mainOnly),
      );
      const keep =
        columns && columns.length
          ? columns.filter((c) => rows.length === 0 || c in rows[0])
          : Object.keys(rows[0] ?? {});
      const lines = [keep.map(csvCell).join(",")];
      for (const row of rows) lines.push(keep.map((c) => csvCell(row[c])).join(","));
      const blob = new Blob([lines.join("\n") + "\n"], { type: "text/csv" });
      return {
        blob,
        filename: "crible-screen.csv",
        ...(total > rows.length ? { truncatedFrom: total } : {}),
      };
    },

    async presets(): Promise<Preset[]> {
      return json<Preset[]>("presets.json", []);
    },

    async company(symbol): Promise<CompanyDetail | null> {
      // the history is read shard by shard, never held: each symbol's answer
      // is kept instead — the dataset does not change while the engine runs.
      // A failure is not kept.
      if (!(await published())) return null;
      const kept = companies.get(symbol);
      if (kept) return kept;
      const answer = engine.attempt(() => loadCompany(symbol)).catch((err: unknown) => {
        companies.delete(symbol);
        throw err;
      });
      companies.set(symbol, answer);
      if (companies.size > COMPANY_CACHE_SIZE) companies.delete(companies.keys().next().value as string);
      return answer;
    },

    async status(): Promise<StatusResponse> {
      if (!(await published())) return { snapshot: false };
      return json<StatusResponse>("status.json", { snapshot: false });
    },

    async providers(): Promise<ProviderInfo[]> {
      return json<ProviderInfo[]>("providers.json", []);
    },

    async fields(): Promise<FieldInfo[]> {
      if (!(await published())) return [];
      return engine.attempt(describe);
    },

    prices: (symbol) => engine.attempt(async (): Promise<PriceBar[]> => {
      // disjoint, symbol-sorted shards: at most one can hold the symbol
      const shard = (await manifest())?.prices?.shards.find(
        (s) => s.min_symbol <= symbol && symbol <= s.max_symbol,
      );
      if (!shard) return [];
      // strftime in SQL keeps the shape byte-identical to the API contract
      const rows = await engine.query(
        "SELECT strftime(date, '%Y-%m-%d') AS date, open, high, low, close, adj_close, volume, source" +
          ` FROM read_parquet('${shard.file.replaceAll("'", "''")}') WHERE symbol = ? ORDER BY date`,
        [symbol],
        [shard.file],
      );
      return rows.map(normalizeRow) as unknown as PriceBar[];
    }),

    async search(q): Promise<SearchHit[]> {
      const site = q.trim() ? await manifest() : null;
      if (!site) return [];
      // the columns of the search, read once per engine (~1.5 MB): over HTTP
      // on every keystroke they would lag, at boot nobody needs them yet
      // a literal substring, like the API: LIKE's own % and _ are escaped
      const needle = q.trim().replace(/\\/g, "\\\\").replace(/%/g, "\\%").replace(/_/g, "\\_");
      const rows = await engine.attempt(async () => {
        const held = new Set((await engine.query("DESCRIBE universe")).map((row) => String(row.column_name)));
        const select = searchSelect(held, (await whitelist()).has("main_listing"));
        await engine.query(`CREATE TEMP TABLE IF NOT EXISTS search_names AS ${select}`);
        return engine.query(
          "SELECT symbol, name, country, sector FROM search_names" +
            " WHERE symbol ILIKE ? ESCAPE '\\' OR name ILIKE ? ESCAPE '\\'" +
            " ORDER BY upper(symbol) = upper(?) DESC, listing_rank, symbol LIMIT ?",
          [`%${needle}%`, `%${needle}%`, q.trim(), 20],
        );
      });
      return rows.map(normalizeRow) as unknown as SearchHit[];
    },

    restart: () => engine.restart(),

    async requestFetch(): Promise<never> {
      // the hosted demo has no ingest service behind it — the drawer hides
      // the button in static mode, this is only the honest contract
      throw new Error("on-demand fetch needs a self-hosted ingest service");
    },
  };
}
