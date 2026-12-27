// The saved presets as records that devices merge: what cannot be read is left
// alone, where it is, and never taken for a deletion.

import { beforeEach, describe, expect, it } from "vitest";
import { customPresetId, deleteCustomPreset, LOST_KEY, mergePresets, PRESETS_KEY, saveCustomPreset } from "../presets-store";
import { isReadable, keyOf, same, toRecords, withRecords } from "../sync/records";

const preset = (name: string, dsl = "piotroski_f >= 7") => ({ id: customPresetId(name), name, description: "custom preset", dsl });
const record = (name: string, dsl?: string) => {
  const { id: _, ...value } = preset(name, dsl);
  return value;
};
const stored = () => JSON.parse(localStorage.getItem(PRESETS_KEY)!) as unknown[];

beforeEach(() => localStorage.clear());

describe("toRecords", () => {
  it("gives one record per name, and sets apart what is damaged or shares one", () => {
    const damaged = [{ ...preset("B"), dsl: 3 }, null, { name: "No id", dsl: "roe > 0" }, { ...preset("C"), listings: "europe" }];
    const { records, unclear, damaged: found } = toRecords([
      preset("A"),
      preset("Twin"),
      { ...preset("twin "), id: "custom-other" },
      ...damaged,
    ]);
    expect([...records]).toEqual([[keyOf("a"), record("A")]]);
    expect(unclear).toEqual(new Set([keyOf("Twin")]));
    expect(found).toEqual(damaged);
  });
});

describe("isReadable", () => {
  it("refuses what this version would show otherwise than it was saved", () => {
    const key = keyOf("A");
    expect(isReadable(key, { ...record("A"), listings: "main" })).toBe(true);
    expect(isReadable(key, { ...record("A"), listings: "europe" })).toBe(false);
    expect(isReadable(key, { ...record("A"), columns: [1] })).toBe(false);
    expect(isReadable(key, record("B"))).toBe(false);
    expect(isReadable(key, null)).toBe(false);
  });
});

describe("withRecords", () => {
  it("changes and removes in place, adds at the end, and touches nothing else", () => {
    const damaged = { ...preset("B"), dsl: 3 };
    const entries = [{ ...preset("A"), id: "custom-own" }, damaged, null, preset("C")];
    const put = new Map([
      [keyOf("P/E > 12"), record("P/E > 12")],
      [keyOf("P/E < 12"), record("P/E < 12")],
      [keyOf("A"), record("a", "roe > 0")],
    ]);
    const next = withRecords(entries, put, [keyOf("C")]);
    expect(next).toEqual([
      { ...record("a", "roe > 0"), id: "custom-own" },
      damaged,
      null,
      preset("P/E > 12"),
      { ...record("P/E < 12"), id: expect.stringMatching(/^custom-p-e-12-/) },
    ]);
    // as this device stores them
    expect(Object.keys(next[3] as object)[0]).toBe("id");
  });
});

describe("mergePresets", () => {
  const base = record("A");
  it("keeps what each side changed", () => {
    const { value, clash } = mergePresets({ ...base, listings: "main" }, { ...base, listings: "main", dsl: "roe > 1" }, base);
    expect([value, clash]).toEqual([{ ...base, dsl: "roe > 1" }, false]);
  });
  it("tells when both changed the same thing, and keeps mine", () => {
    const [mine, theirs] = [record("A", "roe > 1"), record("A", "roe > 2")];
    expect(mergePresets(base, mine, theirs)).toEqual({ value: mine, clash: true });
    expect(mergePresets(undefined, mine, theirs).clash).toBe(true);
    expect(mergePresets(base, mine, mine).clash).toBe(false);
    // no listings: all of them, which is a choice too
    const main = { ...base, listings: "main" as const };
    for (const [a, b] of [[main, base], [base, main]] as const) expect(mergePresets(undefined, a, b)).toEqual({ value: a, clash: true });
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
    localStorage.setItem(PRESETS_KEY, JSON.stringify([damaged, preset("A")]));
    const { presets } = saveCustomPreset("Cheap", "peg_ratio <= 1");
    expect(presets.map((p) => p.name)).toEqual(["A", "Cheap"]);
    expect(presets[1].id).not.toBe("custom-cheap");
    deleteCustomPreset("custom-a");
    expect(stored()).toEqual([damaged, presets[1]]);
    expect(localStorage.getItem(LOST_KEY)).toBeNull();
  });

  it("deletes the preset that was chosen, and nothing else that has its id", () => {
    const [damaged, twin] = [{ ...preset("A"), dsl: 3 }, { ...preset("A"), name: "Twin" }];
    localStorage.setItem(PRESETS_KEY, JSON.stringify([damaged, preset("A"), twin]));
    deleteCustomPreset("custom-a", "Twin");
    expect(stored()).toEqual([damaged, preset("A")]);
    deleteCustomPreset("custom-a");
    expect(stored()).toEqual([damaged]);
  });

  it("notes that it replaced a list that could not be read", () => {
    localStorage.setItem(PRESETS_KEY, "{damaged");
    saveCustomPreset("Cheap", "peg_ratio <= 1");
    expect(stored()).toHaveLength(1);
    expect(localStorage.getItem(LOST_KEY)).not.toBeNull();
  });
});
