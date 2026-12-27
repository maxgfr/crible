// FR-009 AC-2 — custom presets in localStorage: storage failures never
// throw into a click handler, and every name gets its own stable id (two
// all-non-ASCII names must not silently overwrite each other).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  customPresetId,
  deleteCustomPreset,
  findCustomPreset,
  loadCustomPresets,
  saveCustomPreset,
} from "../presets-store";

beforeEach(() => localStorage.clear());
afterEach(() => vi.restoreAllMocks());

describe("customPresetId", () => {
  it("keeps the readable slug for ASCII names", () => {
    expect(customPresetId("Cash cows")).toBe("custom-cash-cows");
  });

  it("gives distinct, stable ids to different non-ASCII names", () => {
    const a = customPresetId("価値株");
    const b = customPresetId("成長株");
    expect(a).not.toBe(b);
    expect(a).toBe(customPresetId("価値株"));
    expect(a).toMatch(/^custom-[a-z0-9-]+$/);
    expect(customPresetId("Café ★")).not.toBe(customPresetId("Café ☆"));
  });

  it("two non-ASCII presets coexist in storage", () => {
    saveCustomPreset("価値株", "piotroski_f >= 7");
    saveCustomPreset("成長株", "revenue_growth > 0.2");
    expect(loadCustomPresets()).toHaveLength(2);
  });

  it("two ASCII names that differ by their signs coexist too", () => {
    // both slugs are "p-e-12": the second preset silently replaced the first
    saveCustomPreset("P/E < 12", "price_to_earnings_ratio < 12");
    saveCustomPreset("P/E > 12", "price_to_earnings_ratio > 12");
    const stored = loadCustomPresets();
    expect(stored.map((p) => p.name)).toEqual(["P/E < 12", "P/E > 12"]);
    expect(new Set(stored.map((p) => p.id)).size).toBe(2);
    expect(stored[0].id).toBe("custom-p-e-12"); // what is already stored keeps its id

    // each one is still replaced by its own name, whatever the letter case
    saveCustomPreset("p/e > 12", "price_to_earnings_ratio >= 12");
    expect(loadCustomPresets().map((p) => p.dsl)).toEqual([
      "price_to_earnings_ratio < 12",
      "price_to_earnings_ratio >= 12",
    ]);
  });
});

describe("the listings of a saved screen", () => {
  it("are kept with it, and all of them when it was saved without saying", () => {
    saveCustomPreset("Old", "piotroski_f >= 7");
    saveCustomPreset("New", "piotroski_f >= 7", true);
    expect(loadCustomPresets().map((p) => p.listings)).toEqual([undefined, "main"]);
    // saved again over every listing
    saveCustomPreset("New", "piotroski_f >= 8");
    expect(loadCustomPresets().map((p) => p.listings)).toEqual([undefined, undefined]);
  });
});

describe("findCustomPreset", () => {
  it("finds the preset a save would replace, outer spaces aside", () => {
    const { presets } = saveCustomPreset("Café ★", "piotroski_f >= 7");
    expect(findCustomPreset(presets, " Café ★ ")?.name).toBe("Café ★");
    expect(findCustomPreset(presets, "Café ☆")).toBeUndefined();
  });
});

describe("storage failures", () => {
  it("save and delete never throw when localStorage refuses the write", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("quota exceeded", "QuotaExceededError");
    });
    expect(() => saveCustomPreset("Cash cows", "fcf_margin >= 0.05")).not.toThrow();
    expect(saveCustomPreset("Cash cows", "fcf_margin >= 0.05")).toEqual({
      presets: [expect.objectContaining({ id: "custom-cash-cows" })],
      persisted: false,
    });
    expect(() => deleteCustomPreset("custom-cash-cows")).not.toThrow();
    expect(deleteCustomPreset("custom-cash-cows").persisted).toBe(false);
  });

  it("reports a write that landed", () => {
    expect(saveCustomPreset("Cash cows", "fcf_margin >= 0.05").persisted).toBe(true);
    expect(deleteCustomPreset("custom-cash-cows")).toEqual({ presets: [], persisted: true });
  });
});
