// The engine's life: one boot, a stop when the page is left, one retry when
// the engine was lost under a query, and a reason when it cannot run.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { superviseEngine, type Engine, type EngineRunner } from "../data/engine";
import { EngineError } from "../data/types";

type Answer = (sql: string) => Promise<Record<string, unknown>[]>;

const never: Answer = () => new Promise(() => {});
const ok: Answer = async (sql) => [{ sql }];

/** One scripted answer per boot; the last one repeats. */
function scripted(...answers: (Answer | Error)[]) {
  const closed: number[] = [];
  const signals: AbortSignal[] = [];
  const boot = vi.fn(async (signal: AbortSignal): Promise<EngineRunner> => {
    const attempt = signals.push(signal) - 1;
    const answer = answers[Math.min(attempt, answers.length - 1)];
    if (answer instanceof Error) throw answer;
    return { query: (sql) => answer(sql), close: () => closed.push(attempt) };
  });
  return { boot, closed, signals, engine: superviseEngine(boot) };
}

function setVisible(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", { value: state, configurable: true });
  document.dispatchEvent(new Event("visibilitychange"));
}

/** what every method of the static client does */
const ask = (engine: Engine, sql: string) => engine.attempt(() => engine.query(sql));

const settle = () => vi.advanceTimersByTimeAsync(0);

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  vi.useRealTimers();
  Reflect.deleteProperty(document, "visibilityState");
});

describe("engine — boots", () => {
  it("boots once for any number of queries at once", async () => {
    const { engine, boot } = scripted(ok);
    expect(boot).not.toHaveBeenCalled(); // nothing before the first query
    await Promise.all([ask(engine, "a"), ask(engine, "b"), ask(engine, "c")]);
    expect(boot).toHaveBeenCalledTimes(1);
  });

  it("restart() abandons a boot that hangs, and the next query gets a new one", async () => {
    const { engine, boot, signals } = scripted(ok);
    boot.mockImplementationOnce((signal) => {
      signals.push(signal);
      return new Promise(() => {});
    });
    const stuck = ask(engine, "a");
    const outcome = expect(stuck).rejects.toMatchObject({ kind: "engine" });
    await settle();
    engine.restart();
    await outcome; // not run again: somebody asked for the stop
    expect(signals[0].aborted).toBe(true);
    expect(await ask(engine, "b")).toEqual([{ sql: "b" }]);
  });
});

describe("engine — the page goes away and comes back", () => {
  it("frees the engine on pagehide and boots again on the next query", async () => {
    const { engine, boot, closed } = scripted(ok);
    await ask(engine, "a");
    window.dispatchEvent(new Event("pagehide"));
    await settle();
    expect(closed).toEqual([0]);
    expect(await ask(engine, "b")).toEqual([{ sql: "b" }]);
    expect(boot).toHaveBeenCalledTimes(2);
  });

  it("runs an interrupted query again once the page is visible, not before", async () => {
    const { engine, boot } = scripted(never, ok);
    const pending = ask(engine, "a");
    await settle();
    setVisible("hidden");
    window.dispatchEvent(new Event("pagehide"));
    await vi.advanceTimersByTimeAsync(60_000);
    expect(boot).toHaveBeenCalledTimes(1);
    setVisible("visible");
    expect(await pending).toEqual([{ sql: "a" }]);
    expect(boot).toHaveBeenCalledTimes(2);
  });

  it("replaces an engine that no longer answers after the phone suspended the tab", async () => {
    let suspended = false;
    const { engine, boot } = scripted((sql) => (suspended ? never(sql) : ok(sql)), ok);
    await ask(engine, "a");
    setVisible("hidden");
    suspended = true;
    setVisible("visible");
    await vi.advanceTimersByTimeAsync(6_000);
    expect(await ask(engine, "b")).toEqual([{ sql: "b" }]);
    expect(boot).toHaveBeenCalledTimes(2);
  });

  it("keeps an engine that still answers, and one that is busy downloading", async () => {
    let finish: (rows: Record<string, unknown>[]) => void = () => {};
    const slow = new Promise<Record<string, unknown>[]>((resolve) => {
      finish = resolve;
    });
    const { engine, boot } = scripted((sql) => (sql === "slow" ? slow : ok(sql)));
    await ask(engine, "a");
    setVisible("visible");
    await vi.advanceTimersByTimeAsync(6_000);
    const pending = ask(engine, "slow");
    await settle();
    setVisible("visible");
    await vi.advanceTimersByTimeAsync(60_000);
    finish([{ done: true }]);
    expect(await pending).toEqual([{ done: true }]);
    expect(boot).toHaveBeenCalledTimes(1);
  });
});

describe("engine — failures carry a reason", () => {
  const failing = async (message: string) => {
    const { engine, boot, closed } = scripted(async () => {
      throw new Error(message);
    });
    const outcome = ask(engine, "a").catch((err: unknown) => err);
    await settle();
    return { err: await outcome, boot, closed };
  };

  it("memory: said once, on an engine that is then dropped", async () => {
    const { err, boot, closed } = await failing(
      "Out of Memory Error: could not allocate block of size 256.0 KiB (190.5 MiB/190.7 MiB used)",
    );
    expect(err).toBeInstanceOf(EngineError);
    expect(err).toMatchObject({ kind: "memory" });
    expect(boot).toHaveBeenCalledTimes(1); // trying again at once cannot help
    expect(closed).toEqual([0]);
  });

  it("network: tried again once on a fresh engine, then said", async () => {
    const { err, boot } = await failing("Range request for https://x/latest.parquet failed with error: NetworkError");
    expect(err).toMatchObject({ kind: "network" });
    expect(boot).toHaveBeenCalledTimes(2);
  });

  // the engine's own words for a 404, not "IO Error" nor a status code
  const MISSING = "Invalid Error: Opening file 'history-ab-001.parquet' failed with error: Failed to open file";

  it("a file a redeploy took away is a network failure: tried again on a fresh engine", async () => {
    const { err, boot } = await failing(MISSING);
    expect(err).toMatchObject({ kind: "network" });
    expect(boot).toHaveBeenCalledTimes(2);
  });

  it("a neighbour of the query that failed on the network is run again too", async () => {
    const { engine, boot } = scripted((sql) => (sql === "missing" ? Promise.reject(new Error(MISSING)) : never(sql)), ok);
    const answers = Promise.all([ask(engine, "missing"), ask(engine, "neighbour")]);
    await settle();
    expect(await answers).toEqual([[{ sql: "missing" }], [{ sql: "neighbour" }]]);
    expect(boot).toHaveBeenCalledTimes(2); // one new engine for both
  });

  it.each([
    ["network", MISSING],
    ["memory", "Out of Memory Error: could not allocate block of size 256.0 KiB"],
  ])("a neighbour that cannot run either gives the real reason: %s", async (kind, message) => {
    const fails: Answer = async () => {
      throw new Error(message);
    };
    const { engine } = scripted((sql) => (sql === "a" ? fails(sql) : never(sql)), fails);
    const outcomes = Promise.allSettled([ask(engine, "a"), ask(engine, "neighbour")]);
    await settle();
    expect(await outcomes).toMatchObject([{ reason: { kind } }, { reason: { kind } }]);
  });

  it.each([
    ["the page's own request", new TypeError("Failed to fetch")],
    ["the worker's, Chrome", new Error("Uncaught TypeError: network error")],
    ["the worker's, Safari", new Error("TypeError: The network connection was lost.")],
  ])("a boot whose download fails is a network failure too: %s", async (_, cause) => {
    const { engine } = scripted(cause);
    const outcome = expect(ask(engine, "a")).rejects.toMatchObject({ kind: "network" });
    await settle();
    await outcome;
  });

  it("a SQL error is the query's own: no retry, same engine", async () => {
    const { err, boot, closed } = await failing('Binder Error: Referenced column "x" not found');
    expect(err).not.toBeInstanceOf(EngineError);
    expect(boot).toHaveBeenCalledTimes(1);
    expect(closed).toEqual([]);
  });
});
