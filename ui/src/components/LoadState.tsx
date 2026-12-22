// What the first load shows instead of results: what is being downloaded
// while it runs, why it stopped when it fails, and a way to try again in both
// cases — never an endless spinner, never an empty grid that reads "no match".

import { useEffect, useState, useSyncExternalStore } from "react";
import type { EngineError } from "../data";
import { bootProgress, onBootProgress } from "../data/boot-progress";

// no news for this long: offer to start over
const STALLED_MS = 20_000;

const megabytes = (bytes: number) => (bytes / 1e6).toFixed(0);

/** `quiet`: results are on screen already, only a stall is worth a line. */
export function LoadingPanel({ onRetry, quiet = false }: { onRetry: () => void; quiet?: boolean }) {
  const progress = useSyncExternalStore(onBootProgress, bootProgress);
  const [stalled, setStalled] = useState(false);
  useEffect(() => {
    setStalled(false);
    const timer = setTimeout(() => setStalled(true), STALLED_MS);
    return () => clearTimeout(timer);
  }, [progress]);

  if (quiet && !stalled) return null;
  let text = "Running the first screen…";
  if (progress?.step === "engine") {
    const size = progress.loaded > 0 ? ` — ${megabytes(progress.loaded)} MB unpacked` : "";
    text = `Loading the query engine${size}…`;
  } else if (progress?.step === "data") {
    text = "Opening the dataset…";
  }
  return (
    <div className={quiet ? "load-failure" : "grid-wrap"} aria-busy="true">
      {!quiet && <p className="meta">{text}</p>}
      {stalled && (
        <p className="meta" role="status">
          This is taking longer than usual, the connection may be slow.{" "}
          <button type="button" onClick={onRetry}>
            Start over
          </button>
        </p>
      )}
    </div>
  );
}

const REASONS: Record<EngineError["kind"], string> = {
  memory:
    "This device ran out of memory for the screener. Close other tabs or show fewer columns, then try again.",
  network: "The data could not be downloaded. Check the connection, then try again.",
  engine: "The screener's engine stopped. This happens when a phone puts the page to sleep.",
};

export function FailurePanel({ error, onRetry }: { error: EngineError; onRetry: () => void }) {
  return (
    <div className="load-failure" role="alert">
      <p>{REASONS[error.kind]}</p>
      <button type="button" onClick={onRetry}>
        Try again
      </button>
      <details>
        <summary>Details</summary>
        <code>{error.message}</code>
      </details>
    </div>
  );
}
