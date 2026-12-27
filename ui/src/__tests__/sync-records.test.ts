// The saved presets as records that devices merge: what cannot be read is left
// alone, where it is, and never taken for a deletion.

import { beforeEach, describe, expect, it } from "vitest";
import { deleteCustomPreset, LOST_KEY, PRESETS_KEY, saveCustomPreset } from "../presets-store";
import { isReadable, keyOf, same, toRecords, withRecords } from "../sync/records";

const preset = (id: string, dsl = "piotroski_f >= 7") => ({ id, name: id, description: "custom preset", dsl });
const stored = () => JSON.parse(localStorage.getItem(PRESETS_KEY)!) as unknown[];

beforeEach(() => localStorage.clear());

describe("toRecords", () => {
  it("gives one record per preset, and sets apart what is damaged or shares an id", () => {
    const twin = preset("custom-twin");
    const nameless = { name: "No id", dsl: "roe > 0" };
    const { records, unclear, nameless: without } = toRecords([
      preset("custom-a"),
      twin,
      { ...preset("custom-b"), dsl: 3 },
      { ...twin, name: "Other" },
      null,
      nameless,
    ]);
    expect([...records]).toEqual([[keyOf("custom-a"), preset("custom-a")]]);
    expect(unclear).toEqual(new Set([keyOf("custom-twin"), keyOf("custom-b")]));
    expect(without).toEqual([null, nameless]);
  });
});

describe("isReadable", () => {
  it("refuses what this version would show otherwise than it was saved", () => {
    const key = keyOf("custom-a");
    expect(isReadable(key, { ...preset("custom-a"), listings: "main" })).toBe(true);
    expect(isReadable(key, { ...preset("custom-a"), listings: "europe" })).toBe(false);
    expect(isReadable(key, { ...preset("custom-a"), columns: [1] })).toBe(false);
    expect(isReadable(key, preset("custom-b"))).toBe(false);
  });
});

describe("withRecords", () => {
  it("changes and removes in place, adds at the end, and touches nothing else", () => {
    const damaged = { id: "custom-b", dsl: 3 };
    const entries = [preset("custom-a"), damaged, null, preset("custom-c")];
    const put = new Map([
      [keyOf("custom-d"), preset("custom-d")],
      [keyOf("custom-a"), preset("custom-a", "roe > 0")],
    ]);
    expect(withRecords(entries, put, [keyOf("custom-c")])).toEqual([
      preset("custom-a", "roe > 0"),
      damaged,
      null,
      preset("custom-d"),
    ]);
  });
});

describe("same", () => {
  it("compares the content, whatever the order of the fields", () => {
    expect(same({ a: 1, b: [2] }, { b: [2], a: 1 })).toBe(true);
    expect(same({ a: 1 }, { a: 2 })).toBe(false);
    expect(same(undefined, { a: 1 })).toBe(false);
  });
});

describe("a change of the user", () => {
  it("keeps the entries that cannot be read", () => {
    const damaged = { id: "custom-cheap", name: "Cheap", dsl: 3 };
    localStorage.setItem(PRESETS_KEY, JSON.stringify([damaged, preset("custom-a")]));
    const { presets } = saveCustomPreset("Cheap", "peg_ratio <= 1");
    expect(presets.map((p) => p.name)).toEqual(["custom-a", "Cheap"]);
    expect(presets[1].id).not.toBe("custom-cheap");
    deleteCustomPreset("custom-a");
    expect(stored()).toEqual([damaged, presets[1]]);
    expect(localStorage.getItem(LOST_KEY)).toBeNull();
  });

  it("notes that it replaced a list that could not be read", () => {
    localStorage.setItem(PRESETS_KEY, "{damaged");
    saveCustomPreset("Cheap", "peg_ratio <= 1");
    expect(stored()).toHaveLength(1);
    expect(localStorage.getItem(LOST_KEY)).not.toBeNull();
  });
});
