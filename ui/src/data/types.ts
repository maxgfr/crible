// FR-007 — the shared data contract. One DataClient interface, two
// implementations: api-client (same-origin FastAPI, the self-hosted default)
// and static-client (DuckDB-WASM over published Parquet, the hosted site).

export interface ScreenResponse {
  rows: Record<string, unknown>[];
  total: number;
  page: number;
  tookMs: number;
  hint?: string;
  /** the listings these rows were really taken from: all of them on a dataset
   *  that does not know the main ones, whatever was asked */
  listings?: "main" | "all";
}

export interface DslErrorDetail {
  error: string;
  position: number | null;
  hint: string | null;
}

export interface Preset {
  id: string;
  name: string;
  description: string;
  dsl: string;
  /** grid columns the preset surfaces on pick; optional — older published
   *  presets.json (and custom presets) don't carry it */
  columns?: string[] | null;
  /** custom presets: "main" when saved with only the main listing of each
   *  company; absent, the preset is over every listing */
  listings?: "main";
}

export interface CompanyDetail {
  profile: Record<string, unknown>;
  periods: Record<string, unknown>[];
  /** the self-hosted API, for a company without periods: "queued" for the
   *  crawl, or "unavailable" where nothing crawls */
  queue?: { state: string };
}

export interface IngestHeartbeat {
  universe?: number;
  crawled?: number;
  coverage_pct?: number;
  freshness?: Record<string, number>;
  requests_last_hour?: number;
  budget_per_hour?: number;
  last_cycle?: { fetched: number; failed: number };
  providers?: Record<string, string>;
  esef_resolved?: number;
  esef_unmatched?: number;
  edgar_resolved?: number;
  edgar_unmatched?: number;
  ts?: number;
}

export interface StatusResponse {
  universe?: number;
  by_region?: Record<string, number>;
  ingest?: IngestHeartbeat;
  snapshot?: boolean;
  generated_at?: number;
}

export interface ProviderInfo {
  id: string;
  kind: "keyless" | "free-key" | "paid";
  key_env_var: string | null;
  enabled: boolean;
}

export interface FieldInfo {
  name: string;
  type: "number" | "string" | "boolean";
}

export interface SearchHit {
  symbol: string;
  name: string | null;
  country: string | null;
  sector: string | null;
}

export interface PriceShard {
  file: string;
  rows: number;
  bytes: number;
  min_symbol: string;
  max_symbol: string;
}

export interface PriceManifest {
  symbols: number;
  bars: number;
  window_days: number;
  max_date: string;
  shards: PriceShard[];
}

/** The export's files laid out for range requests (crible/site_export.py):
 *  one row per company, the universe, and every period of every company in
 *  symbol-sorted shards — `first_symbols[i]` opens shard i. */
export interface BrowserFiles {
  latest: string;
  /** the snapshot's columns in their own order (the file has the grid's first) */
  columns: string[];
  universe: string;
  history: { prefix: string; first_symbols: string[] };
  /** the rows the site opens on (FirstScreen) — absent on an older dataset */
  first?: string | null;
}

/** The answer to the screen nobody typed: no query, one row per company. */
export interface FirstScreen {
  sort: string;
  page_size: number;
  total: number;
  columns: string[];
  rows: unknown[][];
}

export interface SiteManifest {
  schema: number;
  generated_at: number;
  universe_rows: number;
  snapshot_rows: number;
  snapshot_symbols: number;
  /** covered companies by region — optional: older manifests don't carry it */
  snapshot_by_region?: Record<string, number> | null;
  prices: PriceManifest | null;
  /** absent on a dataset exported before the browser files existed */
  browser?: BrowserFiles | null;
  sample: string[];
  commit: string | null;
}

/** One daily bar — the drawer price chart's input. Fields are nullable
 *  because Stooq has no adjusted close and some sources omit volume. */
export interface PriceBar {
  date: string;
  open: number | null;
  high: number | null;
  low: number | null;
  close: number | null;
  adj_close: number | null;
  volume: number | null;
  source: string;
}

export class DslApiError extends Error {
  detail: DslErrorDetail;
  constructor(detail: DslErrorDetail) {
    super(detail.error);
    this.detail = detail;
  }
}

/** The browser could not run the query: too little memory, no network, or an
 *  engine that stopped twice. Never the query's fault — it can be retried. */
export class EngineError extends Error {
  constructor(readonly kind: "memory" | "network" | "engine", message: string) {
    super(message);
  }
}

/** Rows surviving one top-level AND clause — alone, then cumulatively with
 *  every clause before it (the zero-result funnel). */
export interface FunnelCount {
  clause: string;
  alone: number;
  cumulative: number;
}

/** The SQL seam of static mode: DuckDB-WASM in the browser, a scripted
 *  stub in tests. Lives here (not in static-client) so duckdb.ts and
 *  static-client.ts both depend on the contract, never on each other. */
export interface QueryRunner {
  /** `files`: published files the SQL reads by name, beyond the views */
  query(sql: string, params?: unknown[], files?: string[]): Promise<Record<string, unknown>[]>;
}

/** api mode navigates to a server URL; static mode hands back a Blob. */
/** The CSV of a screen, ready to save. `truncatedFrom` is the full match
 *  count when the export stopped at the row cap (10,000) — said out loud,
 *  never a silently partial file. */
export interface CsvExport {
  blob: Blob;
  filename: string;
  truncatedFrom?: number;
}

export interface DataClient {
  /** `columns` is a projection hint: static mode reads only those (plus
   *  symbol) from Parquet; the API returns every column regardless.
   *  `mainOnly`: one row per company (its `main_listing`), without effect on
   *  a dataset older than that column */
  screen(
    query: string,
    sort: string | null,
    page: number,
    pageSize: number,
    columns?: string[],
    mainOnly?: boolean,
  ): Promise<ScreenResponse>;
  /** survivors per top-level AND clause (see FunnelCount) */
  funnel(clauses: string[], mainOnly?: boolean): Promise<FunnelCount[]>;
  exportCsv(query: string, sort: string | null, columns?: string[], mainOnly?: boolean): Promise<CsvExport>;
  presets(): Promise<Preset[]>;
  company(symbol: string): Promise<CompanyDetail | null>;
  status(): Promise<StatusResponse>;
  providers(): Promise<ProviderInfo[]>;
  search(q: string): Promise<SearchHit[]>;
  /** snapshot columns + coarse types — the query builder's field list */
  fields(): Promise<FieldInfo[]>;
  /** published daily bars for one symbol, oldest first — [] when it has none */
  prices(symbol: string): Promise<PriceBar[]>;
  /** static mode only — null while the nightly refresh has not published yet */
  manifest(): Promise<SiteManifest | null>;
  /** api mode only — queue an on-demand fetch for an uncrawled company;
   *  the static demo has no ingest service and rejects */
  requestFetch(symbol: string): Promise<FetchQueued>;
  /** static mode only — drop the in-browser engine; the next call boots a
   *  fresh one (the retry button) */
  restart?(): void;
}

export interface FetchQueued {
  queued: boolean;
  symbol?: string;
  pending?: number;
  note?: string;
}
