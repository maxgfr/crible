// What the first load is doing, for the loading panel: a phone on a slow
// network waits long enough to deserve better than a spinner.

export interface BootProgress {
  step: "engine" | "data";
  /** bytes of the engine unpacked so far, and in all (0 = unknown) */
  loaded: number;
  total: number;
}

let current: BootProgress | null = null;
const listeners = new Set<() => void>();

export function setBootProgress(next: BootProgress | null): void {
  current = next;
  for (const listener of listeners) listener();
}

export const bootProgress = (): BootProgress | null => current;

export function onBootProgress(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}
