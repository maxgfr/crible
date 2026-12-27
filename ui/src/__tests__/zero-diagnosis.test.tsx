// Zero-result diagnosis: split the query into top-level AND clauses, count
// survivors per clause (alone + cumulative), point at the killer clause.

import { cleanup, render, screen as rtl, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { topLevelClauses, toDsl } from "../dsl/explain";
import { parse } from "../dsl/parser";

const totals: Record<string, number> = {};
// the client's funnel() contract: alone + cumulative per clause, stopping
// at the first empty cumulative
vi.mock("../data", () => ({
  funnel: (clauses: string[]) => {
    const out: { clause: string; alone: number; cumulative: number }[] = [];
    for (let i = 0; i < clauses.length; i += 1) {
      const cumulative = totals[clauses.slice(0, i + 1).join(" AND ")] ?? 0;
      out.push({ clause: clauses[i], alone: totals[clauses[i]] ?? 0, cumulative });
      if (cumulative === 0) break;
    }
    return Promise.resolve(out);
  },
}));

import { ZeroDiagnosis } from "../components/ZeroDiagnosis";

afterEach(cleanup);

test("toDsl round-trips comparisons, IN lists, NOT and nesting", () => {
  for (const q of [
    "piotroski_f >= 7",
    "country IN ('FR', 'DE')",
    "NOT (region = 'us')",
    "top10k = false AND primary_listing != true",
    "piotroski_f >= 7 AND (altman_z > 2.99 OR beneish_m < -1.78)",
  ]) {
    expect(toDsl(parse(q))).toBe(q);
  }
});

test("every serialised clause parses back to the condition it came from", () => {
  // a value ending in a backslash used to re-serialise as 'ab\' — an
  // unterminated string, so the funnel threw and the diagnosis vanished
  const query = String.raw`name = 'ab\\' AND sector = 'O\'Neil' AND name != 'a\\\'b' AND revenue > 1e21 AND altman_z < 1e400`;
  const ast = parse(query);
  if (ast.type !== "bool") throw new Error("expected a top-level AND");
  const clauses = topLevelClauses(query);
  expect(clauses).toHaveLength(5);
  const shape = (node: ReturnType<typeof parse>) =>
    node.type === "comparison" ? [node.field, node.op, node.value] : node.type;
  expect(clauses.map((clause) => shape(parse(clause)))).toEqual(ast.operands.map(shape));
});

test("a serialised clause never nests deeper than the query it came from", () => {
  // parentheses around every NOT doubled the depth: past 32 levels the parser
  // refused the clause, and the diagnosis vanished
  const deep = "NOT ".repeat(32) + "revenue > 0";
  const open = "(".repeat(31);
  const nested = `${open}NOT revenue > 0${" OR revenue > 1 AND revenue > 2)".repeat(31)}`;
  for (const clause of [deep, "NOT ".repeat(17) + "(revenue > 0 OR revenue < 1)", nested]) {
    const [first] = topLevelClauses(`${clause} AND altman_z > 1`);
    expect(topLevelClauses(`${first} AND altman_z > 1`)[0]).toBe(first);
  }
});

test("topLevelClauses splits only top-level ANDs", () => {
  expect(topLevelClauses("piotroski_f >= 7 AND altman_z > 2.99 AND montier_c <= 1")).toEqual([
    "piotroski_f >= 7",
    "altman_z > 2.99",
    "montier_c <= 1",
  ]);
  expect(topLevelClauses("piotroski_f >= 7")).toEqual([]);
  expect(topLevelClauses("a >= 1 OR b >= 2")).toEqual([]);
  expect(topLevelClauses("not a query ((")).toEqual([]);
});

test("clauses joined by AND again are the query they come from", () => {
  // the live API counts "clause 1 AND clause 2": without its parentheses an OR
  // clause took the others with it, and the table blamed the wrong condition
  const query = "revenue > 5 AND (sector = 'Tech' OR sector = 'Energy') AND altman_z > 3";
  const clauses = topLevelClauses(query);
  expect(clauses).toHaveLength(3);
  expect(parse(clauses.join(" AND "))).toEqual(parse(query));
});

test("ZeroDiagnosis counts survivors and flags the killer clause", async () => {
  totals["piotroski_f >= 7"] = 549;
  totals["altman_z > 2.99"] = 333;
  totals["montier_c <= 1"] = 126;
  totals["piotroski_f >= 7 AND altman_z > 2.99"] = 105;
  totals["piotroski_f >= 7 AND altman_z > 2.99 AND montier_c <= 1"] = 0;

  render(<ZeroDiagnosis query="piotroski_f >= 7 AND altman_z > 2.99 AND montier_c <= 1" />);
  // clause 1's alone and cumulative counts are legitimately the same number
  await waitFor(() => expect(rtl.getAllByText("549")).toHaveLength(2));
  expect(rtl.getByText("105")).toBeInTheDocument();
  const killer = rtl.getByText("montier_c <= 1").closest("tr");
  expect(killer?.className).toContain("zero-diagnosis-killer");
});

test("ZeroDiagnosis renders nothing for a single-clause query", async () => {
  const { container } = render(<ZeroDiagnosis query="piotroski_f >= 9" />);
  await waitFor(() => expect(container.textContent).toBe(""));
});
