// The saved presets as records that devices merge one by one. The stored
// format is presets-store's own, and does not change.

import type { Preset } from "../data/types";
import { isPreset } from "../presets-store";

const PRESET = "preset/";
export const keyOf = (id: string): string => PRESET + id;
export const isKnown = (key: string): boolean => key.startsWith(PRESET) && key !== PRESET;

const isNames = (value: unknown): boolean =>
  value == null || (Array.isArray(value) && value.every((name) => typeof name === "string"));

/** Whether this version shows all that such a preset says. */
export const isReadable = (key: string, value: unknown): value is Preset =>
  isPreset(value) &&
  keyOf(value.id) === key &&
  (value.description === undefined || typeof value.description === "string") &&
  (value.listings === undefined || value.listings === "main") &&
  isNames(value.columns);

const keyIn = (entry: unknown): string | undefined => {
  const id = (entry as Partial<Preset> | null)?.id;
  return typeof id === "string" && id !== "" ? keyOf(id) : undefined;
};

export interface Entries {
  records: Map<string, Preset>;
  /** Keys of the entries that cannot be read, or that share one id. */
  unclear: Set<string>;
  /** Entries that do not even say which preset they are. */
  nameless: unknown[];
}

export function toRecords(entries: readonly unknown[]): Entries {
  const records = new Map<string, Preset>();
  const unclear = new Set<string>();
  const nameless: unknown[] = [];
  for (const entry of entries) {
    const key = keyIn(entry);
    if (key === undefined) nameless.push(entry);
    else if (!records.has(key) && isReadable(key, entry)) records.set(key, entry);
    else unclear.add(key);
  }
  for (const key of unclear) records.delete(key);
  return { records, unclear, nameless };
}

/** `entries` after these changes: the others stay as they are, where they are. */
export function withRecords(
  entries: readonly unknown[],
  put: ReadonlyMap<string, unknown>,
  remove: readonly string[],
): unknown[] {
  const added = new Map(put);
  const kept = entries.flatMap((entry) => {
    const key = keyIn(entry);
    if (key === undefined) return [entry];
    if (remove.includes(key)) return [];
    if (!added.has(key)) return [entry];
    const value = added.get(key);
    added.delete(key);
    return [value];
  });
  return [...kept, ...added.values()];
}

/** The same content, whatever the order of its fields. */
const text = (value: unknown): string =>
  JSON.stringify(value, (_, v: unknown) =>
    typeof v === "object" && v !== null && !Array.isArray(v)
      ? Object.fromEntries(Object.entries(v).sort(([a], [b]) => (a < b ? -1 : 1)))
      : v,
  ) ?? "";
export const same = (a: unknown, b: unknown): boolean => text(a) === text(b);
