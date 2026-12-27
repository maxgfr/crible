// The saved presets as records that devices merge one by one. A preset is known
// by its name, as when it is saved: its id depends on which ones were there
// before it, and stays this device's own. The stored format is presets-store's,
// and does not change.

import type { Preset } from "../data/types";
import { freePresetId, isPreset, nameKey } from "../presets-store";

export type Content = Omit<Preset, "id">;

const PRESET = "preset/";
export const keyOf = (name: string): string => PRESET + nameKey(name);
export const isKnown = (key: string): boolean => key.startsWith(PRESET) && key !== PRESET;

const isNames = (value: unknown): boolean =>
  value == null || (Array.isArray(value) && value.every((name) => typeof name === "string"));

/** Whether this version shows all that such a preset says. */
export function isReadable(key: string, value: unknown): value is Content {
  const entry = { ...(value as Content | null), id: "any" };
  return (
    isPreset(entry) &&
    isKnown(key) &&
    keyOf(entry.name) === key &&
    typeof (entry.description ?? "") === "string" &&
    (entry.listings === undefined || entry.listings === "main") &&
    isNames(entry.columns)
  );
}

/** A stored entry as a record; undefined when it cannot be read. */
function toRecord(entry: unknown): [key: string, value: Content] | undefined {
  if (!isPreset(entry)) return undefined;
  const { id: _, ...value } = entry;
  const key = keyOf(entry.name);
  return isReadable(key, value) ? [key, value] : undefined;
}

export interface Entries {
  records: Map<string, Content>;
  /** Names that several presets have. */
  unclear: Set<string>;
  /** Entries that cannot be read, where they are. */
  damaged: unknown[];
}

export function toRecords(entries: readonly unknown[]): Entries {
  const records = new Map<string, Content>();
  const unclear = new Set<string>();
  const damaged: unknown[] = [];
  for (const entry of entries) {
    const record = toRecord(entry);
    if (!record) damaged.push(entry);
    else if (records.has(record[0])) unclear.add(record[0]);
    else records.set(...record);
  }
  for (const key of unclear) records.delete(key);
  return { records, unclear, damaged };
}

/** `entries` after these changes: the others stay as they are, where they are. */
export function withRecords(
  entries: readonly unknown[],
  put: ReadonlyMap<string, unknown>,
  remove: readonly string[],
): unknown[] {
  const added = new Map(put) as Map<string, Content>;
  const next = entries.flatMap((entry) => {
    const key = toRecord(entry)?.[0];
    if (key === undefined) return [entry];
    if (remove.includes(key)) return [];
    const value = added.get(key);
    added.delete(key);
    return [value ? { id: (entry as Preset).id, ...value } : entry];
  });
  for (const value of added.values()) next.push({ id: freePresetId(next, value.name), ...value });
  return next;
}

/** The same content, whatever the order of its fields. */
const text = (value: unknown): string =>
  JSON.stringify(value, (_, v: unknown) =>
    typeof v === "object" && v !== null && !Array.isArray(v)
      ? Object.fromEntries(Object.entries(v).sort(([a], [b]) => (a < b ? -1 : 1)))
      : v,
  ) ?? "";
export const same = (a: unknown, b: unknown): boolean => text(a) === text(b);
