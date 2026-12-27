// DuckDB-WASM bootstrap for static mode — self-hosted bundles (Vite ?url
// imports, no CDN: the site stays fully served from GitHub Pages) reading the
// published Parquet artifacts over HTTP range requests.
//
// Nothing is materialised: 308 columns × 42k companies held as a table took
// more memory than a phone gives a tab. `snapshot_latest` is a VIEW over the
// one-row-per-company file the export prepares (crible/site_export.py), so a
// screen downloads the columns it names and nothing else.
//
// Only the EH (wasm exceptions) bundle ships: every browser that can run the
// screener supports it, and the MVP fallback doubled the Pages deploy.

import * as duckdb from "@duckdb/duckdb-wasm";
import wasmEh from "@duckdb/duckdb-wasm/dist/duckdb-eh.wasm?url";
import workerEh from "@duckdb/duckdb-wasm/dist/duckdb-browser-eh.worker.js?url";
import { setBootProgress, type BootProgress } from "./boot-progress";
import type { EngineRunner } from "./engine";
import type { BrowserFiles } from "./types";

// What the engine may hold (downloaded columns included — it drops those
// first). Past it a query fails with a message; past the tab's own, unknown
// limit the phone kills the page without one.
export const MEMORY_LIMIT = "200MB";

// file names come from manifest.json — quote them as SQL string literals
export function sqlString(text: string): string {
  return `'${text.replaceAll("'", "''")}'`;
}

// duckdb-wasm downloads whole files unless told otherwise
// (forceFullHTTPReads defaults to true). GitHub Pages answers the probing
// HEAD with 200 rather than 206, which reads as "no range support" when HEAD
// is trusted: the size then comes from the HEAD, the support from a one-byte
// GET. Full reads stay allowed — refusing them requires that 206.
export const RANGE_READS = {
  forceFullHTTPReads: false,
  allowFullHTTPReads: true,
  reliableHeadRequests: false,
} as const;

/** duckdb-wasm sends parameters as JSON, which has no infinity (it became
 * null: no row at all) and in which an integer between 2^63 and 2^64 is
 * refused. No figure is that large: the nearest number that passes, on the
 * same side, compares the same. */
function sendable(param: unknown): unknown {
  if (typeof param !== "number" || Math.abs(param) < 2 ** 63) return param;
  return Math.sign(param) * Math.min(Math.max(Math.abs(param), 2 ** 64), Number.MAX_VALUE);
}

const identifier = (name: string) => `"${name.replaceAll('"', '""')}"`;

interface Queryable {
  query(sql: string): Promise<unknown>;
}

/** The parquet extension from the site itself (the build self-hosts it,
 * vite.config.ts), falling back to DuckDB's own host — a dev server or a
 * build without the copy still works. */
async function loadParquet(conn: Queryable, repository: string): Promise<void> {
  try {
    await conn.query(`SET custom_extension_repository = ${sqlString(repository)}`);
    await conn.query("LOAD parquet");
  } catch {
    await conn.query("RESET custom_extension_repository");
    await conn.query("LOAD parquet");
  }
}

/** snapshot_latest on a dataset exported before the browser files existed:
 * find each company's latest row from two columns, then read the others from
 * those rows on demand. The same selection as crible/runtime.py. */
const LATEST_FROM_SNAPSHOT = [
  `CREATE TABLE latest_rows AS SELECT n FROM (
     SELECT file_row_number AS n,
            row_number() OVER (PARTITION BY symbol ORDER BY period DESC) AS _rn
     FROM read_parquet('snapshot.parquet', file_row_number = true)
   ) WHERE _rn = 1`,
  `CREATE VIEW snapshot_latest AS SELECT * EXCLUDE (file_row_number)
     FROM read_parquet('snapshot.parquet', file_row_number = true)
     WHERE file_row_number IN (SELECT n FROM latest_rows)`,
];

/** duckdb-wasm answers nothing when the engine's own download fails: the
 * rejection stays in the worker and instantiate() waits for ever. This worker
 * rethrows it, which the page receives as an `error` event. */
function startWorker(): Worker {
  const script = new URL(workerEh, document.baseURI).href;
  const source =
    `addEventListener("unhandledrejection", (e) => setTimeout(() => { throw e.reason; }));\n` +
    `importScripts(${JSON.stringify(script)});`;
  const address = URL.createObjectURL(new Blob([source], { type: "text/javascript" }));
  const worker = new Worker(address);
  worker.addEventListener("message", () => URL.revokeObjectURL(address), { once: true });
  return worker;
}

export async function createDuckDbRunner(
  base: string,
  browser: BrowserFiles | null = null,
  signal?: AbortSignal,
): Promise<EngineRunner> {
  // abandoned while the manifest or this chunk was downloading: an abort that
  // already happened fires no event, and a second engine would start
  if (signal?.aborted) throw new Error("the boot was abandoned");
  // the progress on screen is the current boot's, never an abandoned one's
  const progress = (next: BootProgress | null) => {
    if (!signal?.aborted) setBootProgress(next);
  };
  const worker = startWorker();
  const crashed = new Promise<never>((_, reject) => {
    // a script that failed to load gives an event without a message
    worker.addEventListener("error", (e) => reject(new Error(e.message || "Failed to fetch the query engine")));
  });
  crashed.catch(() => {}); // only the instantiation below waits for it
  // terminate() also interrupts a boot nobody waits for any more
  signal?.addEventListener("abort", () => {
    worker.terminate();
    setBootProgress(null);
  });
  try {
    const db = new duckdb.AsyncDuckDB(new duckdb.VoidLogger(), worker);
    progress({ step: "engine", loaded: 0, total: 0 });
    await Promise.race([
      crashed,
      db.instantiate(new URL(wasmEh, document.baseURI).href, null, (p) =>
        progress({ step: "engine", loaded: p.bytesLoaded, total: p.bytesTotal }),
      ),
    ]);
    progress({ step: "data", loaded: 0, total: 0 });
    await db.open({ filesystem: RANGE_READS });

    const url = (name: string) => new URL(`${base}data/${name}`, document.baseURI).href;
    const registered = new Map<string, Promise<void>>();
    const register = (name: string): Promise<void> => {
      let done = registered.get(name);
      if (!done) {
        done = db.registerFileURL(name, url(name), duckdb.DuckDBDataProtocol.HTTP, false);
        registered.set(name, done);
      }
      return done;
    };

    const conn = await db.connect();
    await conn.query(`SET memory_limit = ${sqlString(MEMORY_LIMIT)}`);
    await loadParquet(conn, new URL(`${base}duckdb-ext`, document.baseURI).href);
    const universe = browser?.universe ?? "universe.parquet";
    await register(universe);
    await conn.query(`CREATE VIEW universe AS SELECT * FROM read_parquet(${sqlString(universe)})`);
    if (browser) {
      await register(browser.latest);
      await conn.query(
        `CREATE VIEW snapshot_latest AS SELECT ${browser.columns.map(identifier).join(", ")}` +
          ` FROM read_parquet(${sqlString(browser.latest)})`,
      );
    } else {
      await register("snapshot.parquet");
      for (const statement of LATEST_FROM_SNAPSHOT) await conn.query(statement);
    }

    return {
      async query(sql, params = [], files = []): Promise<Record<string, unknown>[]> {
        for (const file of files) await register(file);
        if (params.length === 0) {
          const table = await conn.query(sql);
          return table.toArray().map((row) => row.toJSON() as Record<string, unknown>);
        }
        const statement = await conn.prepare(sql);
        try {
          const table = await statement.query(...params.map(sendable));
          return table.toArray().map((row) => row.toJSON() as Record<string, unknown>);
        } finally {
          await statement.close();
        }
      },
      close: () => worker.terminate(),
    };
  } catch (err) {
    // a failed boot is retried by the static client — never leak the worker
    worker.terminate();
    throw err;
  } finally {
    progress(null);
  }
}
