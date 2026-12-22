// The life of the in-browser engine (static mode): booted once, on the first
// query; stopped when the page is left, so a phone gets its memory back;
// started again when it was lost — a tab the phone suspended, a dataset
// redeployed under an open page. Work that outlives its engine is done again
// ONCE, then fails with a reason the UI can say (EngineError).

import { EngineError, type QueryRunner } from "./types";

export interface EngineRunner extends QueryRunner {
  close?(): void;
}

export interface Engine extends QueryRunner {
  /** Run `work` (one or more queries), once more from the start if its engine
   *  went away: a redeployed dataset has other file names, so the SQL itself
   *  may have to be written again. */
  attempt<T>(work: () => Promise<T>): Promise<T>;
  /** drop the engine now — the next query boots a fresh one */
  restart(): void;
}

export type Boot = (signal: AbortSignal) => Promise<EngineRunner>;

const PING_TIMEOUT_MS = 5_000;

/** The engine stopped under the query — `again`: nobody asked it to. `reason`:
 *  the failure of ANOTHER query stopped it. */
class EngineLost extends Error {
  constructor(
    readonly again: boolean,
    readonly reason?: EngineError,
  ) {
    super("the query engine stopped");
  }
}

const MEMORY = /out of memory|memory access out of bounds|enlarge memory|allocation fail|array buffer allocation|WebAssembly\.Memory/i;
// "Opening file '…' failed with error": what duckdb-wasm says of a 404
const NETWORK = /IO Error|Opening file|HTTP|Range request|Reading file|network ?(connection|error)|Failed to fetch|Load failed|magic bytes|No files found/i;

function failure(err: unknown): unknown {
  if (err instanceof EngineError) return err;
  const text = err instanceof Error ? err.message : String(err);
  if (err instanceof EngineLost) return err.reason ?? new EngineError("engine", text);
  if (MEMORY.test(text)) return new EngineError("memory", text);
  if (NETWORK.test(text) || err instanceof TypeError) return new EngineError("network", text);
  return err; // a SQL error is the query's own
}

function visible(): Promise<void> {
  return new Promise((resolve) => {
    const check = () => {
      if (document.visibilityState === "hidden") return;
      document.removeEventListener("visibilitychange", check);
      resolve();
    };
    document.addEventListener("visibilitychange", check);
    // pagehide fires before the page reads as hidden
    setTimeout(check, 0);
  });
}

interface Session {
  runner: Promise<EngineRunner>;
  lost: Promise<never>;
  stop(again: boolean, reason?: EngineError): void;
  ready: boolean;
  busy: number;
}

/** `onLost` runs when an engine is gone, before anything is tried again: what
 *  was read along with it (the names of its files) may be out of date too. */
export function superviseEngine(boot: Boot, onLost: () => void = () => {}): Engine {
  let session: Session | null = null;

  const start = (): Session => {
    const abort = new AbortController();
    let lose: (err: EngineLost) => void = () => {};
    const lost = new Promise<never>((_, reject) => {
      lose = reject;
    });
    lost.catch(() => {}); // only the queries racing it care
    const next: Session = {
      runner: boot(abort.signal),
      lost,
      ready: false,
      busy: 0,
      stop(again, reason) {
        if (session === next) session = null;
        onLost();
        abort.abort();
        next.runner.then((r) => r.close?.(), () => {});
        lose(new EngineLost(again, reason));
      },
    };
    next.runner.then(
      () => {
        next.ready = true;
      },
      () => {
        // a failed boot is never kept: the next query tries again
        if (session === next) session = null;
        onLost();
      },
    );
    return next;
  };

  const query = async (sql: string, params?: unknown[], files?: string[]) => {
    const current = (session ??= start());
    current.busy += 1;
    try {
      const runner = await Promise.race([current.runner, current.lost]);
      return await Promise.race([runner.query(sql, params, files), current.lost]);
    } catch (err) {
      const reason = failure(err);
      // the WASM heap never shrinks and a file that failed to open stays
      // cached: neither engine is worth keeping. The other queries it was
      // running fail with it, for the same reason, and like this one they are
      // worth another try only if the network was at fault.
      if (reason instanceof EngineError && reason.kind !== "engine") current.stop(reason.kind === "network", reason);
      throw err instanceof EngineLost ? err : reason;
    } finally {
      current.busy -= 1;
    }
  };

  // a suspended tab can come back with a worker that never answers again. A
  // busy engine is left alone: its answer may just be slow to download.
  const ping = async () => {
    const current = session;
    if (document.visibilityState !== "visible" || !current?.ready || current.busy) return;
    const runner = await current.runner;
    const alive = await Promise.race([
      runner.query("SELECT 1").then(() => true, () => false),
      new Promise<boolean>((resolve) => setTimeout(() => resolve(false), PING_TIMEOUT_MS)),
    ]);
    if (!alive && session === current) current.stop(true);
  };
  document.addEventListener("visibilitychange", () => void ping());
  window.addEventListener("pagehide", () => session?.stop(true));

  return {
    query,
    async attempt(work) {
      try {
        return await work();
      } catch (err) {
        const again = err instanceof EngineLost ? err.again : err instanceof EngineError && err.kind === "network";
        if (!again) throw failure(err);
      }
      await visible();
      try {
        return await work();
      } catch (err) {
        throw failure(err);
      }
    },
    restart() {
      session?.stop(false);
    },
  };
}
