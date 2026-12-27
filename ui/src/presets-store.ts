// FR-009 AC-2 — edited queries can be saved as new named presets.
// Custom presets live in localStorage (self-hosted, single operator) —
// same try/catch contract as theme.ts: storage may be missing or full, so
// writes report whether they landed.

import type { Preset } from "./data/types";
import { sync } from "./sync/switch";

export const PRESETS_KEY = "crible.custom-presets";
/** Noted when a change replaced stored text that could not be read: what is
 *  missing since then was lost, not deleted (`sync/sync.ts`) */
export const LOST_KEY = "crible.custom-presets.lost";

// storage is outside our control (hand edits, another app on the same
// origin): only entries with the three strings the menu reads are presets —
// a numeric id threw in the menu's grouping and took the whole app down
export function isPreset(entry: unknown): entry is Preset {
  const p = entry as Partial<Preset> | null;
  return (
    !!p &&
    typeof p.id === "string" && p.id !== "" &&
    typeof p.name === "string" &&
    typeof p.dsl === "string" && p.dsl !== ""
  );
}

/** Every stored entry, those the menu cannot show included; null when what is
 *  stored is not a list. Throws when storage is blocked. */
export function storedEntries(): unknown[] | null {
  const raw = localStorage.getItem(PRESETS_KEY);
  if (raw === null) return [];
  try {
    const parsed: unknown = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

/** False: quota or SecurityError, nothing was written. */
export function storeEntries(entries: readonly unknown[]): boolean {
  try {
    localStorage.setItem(PRESETS_KEY, JSON.stringify(entries));
    return true;
  } catch {
    return false;
  }
}

export function loadCustomPresets(): Preset[] {
  try {
    return (storedEntries() ?? []).filter(isPreset);
  } catch {
    return [];
  }
}

/** The custom presets after a change, and whether they reached storage. */
export interface CustomPresetsResult {
  presets: Preset[];
  /** false: quota or SecurityError — the list still updates for this session only */
  persisted: boolean;
}

// an entry the menu cannot show stays where it is: only what the user changes
// is written
function update(change: (entries: unknown[]) => unknown[]): CustomPresetsResult {
  let entries: unknown[] = [];
  try {
    const stored = storedEntries();
    if (stored) entries = stored;
    else localStorage.setItem(LOST_KEY, String(Date.now()));
  } catch {
    /* blocked or full: storeEntries tells */
  }
  const next = change(entries);
  const persisted = storeEntries(next);
  if (persisted) sync.changed();
  return { presets: next.filter(isPreset), persisted };
}

// FNV-1a over the UTF-16 code units: short, stable across sessions
function nameHash(name: string): string {
  let hash = 0x811c9dc5;
  for (let i = 0; i < name.length; i += 1) {
    hash ^= name.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  return (hash >>> 0).toString(36);
}

// ASCII names keep their readable slug (ids already stored stay valid); a
// name with any non-ASCII character also carries a hash of the full name,
// so "価値株" and "成長株" never collapse onto the same "custom-" id
export function customPresetId(name: string): string {
  const slug = name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
  const ascii = [...name].every((ch) => ch.charCodeAt(0) <= 0x7f);
  if (ascii) return `custom-${slug}`;
  return `custom-${slug ? `${slug}-` : ""}${nameHash(name)}`;
}

/** The preset saving under `name` replaces: the one of that name, letter case
 *  and outer spaces aside. Two names can share a slug ("P/E < 12", "P/E > 12")
 *  without being one preset. */
export function findCustomPreset(presets: Preset[], name: string): Preset | undefined {
  const wanted = name.trim();
  return presets.find(
    (p) =>
      customPresetId(p.name.trim()) === customPresetId(wanted) &&
      p.name.trim().toLowerCase() === wanted.toLowerCase(),
  );
}

/** The id of a preset whose own is taken by another name. */
export const otherPresetId = (id: string, name: string): string => `${id}-${nameHash(name)}`;

const idOf = (entry: unknown): unknown => (entry as Partial<Preset> | null)?.id;

export function saveCustomPreset(name: string, dsl: string, mainOnly = false): CustomPresetsResult {
  return update((entries) => {
    const replaced = findCustomPreset(entries.filter(isPreset), name);
    const others = entries.filter((entry) => entry !== replaced);
    let id = replaced?.id ?? customPresetId(name);
    if (others.some((entry) => idOf(entry) === id)) id = otherPresetId(id, name);
    return [...others, { id, name, description: "custom preset", dsl, ...(mainOnly ? { listings: "main" as const } : {}) }];
  });
}

export function deleteCustomPreset(id: string): CustomPresetsResult {
  return update((entries) => entries.filter((entry) => idOf(entry) !== id));
}
