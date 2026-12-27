// The data seam. VITE_DATA_MODE=static (the hosted screener) resolves the
// DuckDB-WASM client through a dynamic import — dead-branch-eliminated from
// the default api build, code-split into a lazy chunk in static builds. The
// self-hosted bundle is byte-for-byte unaffected.

import { apiClient } from "./api-client";
import { EngineError } from "./types";
import type {
  CompanyDetail,
  CsvExport,
  DataClient,
  SiteManifest,
  FieldInfo,
  FunnelCount,
  PriceBar,
  Preset,
  ProviderInfo,
  ScreenResponse,
  SearchHit,
  StatusResponse,
} from "./types";

export const STATIC_MODE = import.meta.env.VITE_DATA_MODE === "static";

let clientPromise: Promise<DataClient> | null = null;

function getClient(): Promise<DataClient> {
  if (clientPromise === null) {
    clientPromise =
      import.meta.env.VITE_DATA_MODE === "static"
        ? import("./static-client").then(
            (m) => m.createStaticClient(),
            (err: unknown) => {
              // a chunk that failed to download is asked for again next call
              clientPromise = null;
              throw new EngineError("network", String(err));
            },
          )
        : Promise.resolve(apiClient);
  }
  return clientPromise;
}

export async function screen(
  query: string,
  sort: string | null,
  page: number,
  pageSize: number,
  columns?: string[],
  mainOnly?: boolean,
): Promise<ScreenResponse> {
  return (await getClient()).screen(query, sort, page, pageSize, columns, mainOnly);
}

export async function funnel(clauses: string[], mainOnly?: boolean): Promise<FunnelCount[]> {
  return (await getClient()).funnel(clauses, mainOnly);
}

export async function exportCsv(
  query: string,
  sort: string | null,
  columns?: string[],
  mainOnly?: boolean,
): Promise<CsvExport> {
  return (await getClient()).exportCsv(query, sort, columns, mainOnly);
}

export async function presets(): Promise<Preset[]> {
  return (await getClient()).presets();
}

export async function company(symbol: string): Promise<CompanyDetail | null> {
  return (await getClient()).company(symbol);
}

export async function status(): Promise<StatusResponse> {
  return (await getClient()).status();
}

export async function providers(): Promise<ProviderInfo[]> {
  return (await getClient()).providers();
}

export async function search(q: string): Promise<SearchHit[]> {
  return (await getClient()).search(q);
}

export async function fields(): Promise<FieldInfo[]> {
  return (await getClient()).fields();
}

export async function prices(symbol: string): Promise<PriceBar[]> {
  return (await getClient()).prices(symbol);
}

export async function manifest(): Promise<SiteManifest | null> {
  return (await getClient()).manifest();
}

export async function requestFetch(symbol: string) {
  return (await getClient()).requestFetch(symbol);
}

export async function restart(): Promise<void> {
  (await getClient()).restart?.();
}

export { DslApiError, EngineError } from "./types";
export type {
  CompanyDetail,
  CsvExport,
  DataClient,
  SiteManifest,
  DslErrorDetail,
  FieldInfo,
  FunnelCount,
  IngestHeartbeat,
  PriceBar,
  PriceManifest,
  PriceShard,
  Preset,
  ProviderInfo,
  ScreenResponse,
  SearchHit,
  StatusResponse,
} from "./types";
