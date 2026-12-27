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
export function nameHash(name: string): string {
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

/** What makes a name the same one: letter case and outer spaces aside. A name
 *  with any non-ASCII character is taken as it is, like its id. Two names can
 *  share a slug ("P/E < 12", "P/E > 12") without being one preset. */
export function nameKey(name: string): string {
  const trimmed = name.trim();
  return customPresetId(trimmed) === customPresetId(trimmed.toLowerCase()) ? trimmed.toLowerCase() : trimmed;
}

/** The preset saving under `name` replaces. */
export const findCustomPreset = (presets: Preset[], name: string): Preset | undefined =>
  presets.find((p) => nameKey(p.name) === nameKey(name));

/** The id of a new preset beside these entries: another name may have its own. */
export function freePresetId(entries: readonly unknown[], name: string): string {
  const taken = new Set(entries.map((entry) => (entry as Partial<Preset> | null)?.id));
  let id = customPresetId(name);
  while (taken.has(id)) id = `${id}-${nameHash(name)}`;
  return id;
}

type Content = Omit<Preset, "id">;

/** A preset changed on two sides since `base`, field by field. Where both
 *  changed the same field, that of `mine`: a clash. Without a `base`, so is any
 *  difference: a field that is not there says something too. */
export function mergePresets(base: Content | undefined, mine: Content, theirs: Content): { value: Content; clash: boolean } {
  let clash = false;
  const value: Record<string, unknown> = {};
  for (const key of new Set([...Object.keys(theirs), ...Object.keys(mine)]) as Set<keyof Content>) {
    const [was, a, b] = [base, mine, theirs].map((side) => JSON.stringify(side?.[key]));
    if (a !== b && (!base || (a !== was && b !== was))) clash = true;
    const kept = base && a === was ? theirs[key] : mine[key];
    if (kept !== undefined) value[key] = kept;
  }
  return { value: value as unknown as Content, clash };
}

export function saveCustomPreset(name: string, dsl: string, mainOnly = false): CustomPresetsResult {
  return update((entries) => {
    const replaced = findCustomPreset(entries.filter(isPreset), name);
    const others = entries.filter((entry) => entry !== replaced);
    const isFree = replaced && !others.some((entry) => (entry as Partial<Preset> | null)?.id === replaced.id);
    const id = isFree ? replaced.id : freePresetId(others, name);
    return [...others, { id, name, description: "custom preset", dsl, ...(mainOnly ? { listings: "main" as const } : {}) }];
  });
}

/** `name` tells between two presets that share an id, which only a hand edit
 *  gives. An entry that the menu does not show is not what was deleted. */
export function deleteCustomPreset(id: string, name?: string): CustomPresetsResult {
  return update((entries) => {
    const gone = entries.find((e) => isPreset(e) && e.id === id && (name === undefined || e.name === name));
    return entries.filter((entry) => entry !== gone);
  });
}
