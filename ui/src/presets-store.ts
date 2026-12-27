// FR-009 AC-2 — edited queries can be saved as new named presets.
// Custom presets live in localStorage (self-hosted, single operator) —
// same try/catch contract as theme.ts: storage may be missing or full, so
// writes report whether they landed.

import type { Preset } from "./data/types";

const KEY = "crible.custom-presets";

// storage is outside our control (hand edits, another app on the same
// origin): only entries with the three strings the menu reads are presets —
// a numeric id threw in the menu's grouping and took the whole app down
function isPreset(entry: unknown): entry is Preset {
  const p = entry as Partial<Preset> | null;
  return (
    !!p &&
    typeof p.id === "string" && p.id !== "" &&
    typeof p.name === "string" &&
    typeof p.dsl === "string" && p.dsl !== ""
  );
}

export function loadCustomPresets(): Preset[] {
  try {
    const raw = localStorage.getItem(KEY);
    const parsed: unknown = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed.filter(isPreset) : [];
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

function persist(presets: Preset[]): CustomPresetsResult {
  try {
    localStorage.setItem(KEY, JSON.stringify(presets));
    return { presets, persisted: true };
  } catch {
    return { presets, persisted: false };
  }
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

export function saveCustomPreset(name: string, dsl: string, mainOnly = false): CustomPresetsResult {
  const stored = loadCustomPresets();
  const replaced = findCustomPreset(stored, name);
  const others = stored.filter((p) => p !== replaced);
  let id = replaced?.id ?? customPresetId(name);
  if (others.some((p) => p.id === id)) id = `${id}-${nameHash(name)}`;
  return persist([...others, { id, name, description: "custom preset", dsl, ...(mainOnly ? { listings: "main" as const } : {}) }]);
}

export function deleteCustomPreset(id: string): CustomPresetsResult {
  return persist(loadCustomPresets().filter((p) => p.id !== id));
}
