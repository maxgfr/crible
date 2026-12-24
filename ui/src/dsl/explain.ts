// Zero-result explainability: split a query into its top-level AND clauses
// so the empty state can count survivors per clause. The serializer mirrors
// the parser exactly — never a second grammar.

import { type AstNode, parse, quote } from "./parser";

function literal(value: number | string): string {
  if (typeof value === "string") return quote(value);
  // ±Infinity (a literal past the double range, 1e400) has no spelling in the
  // grammar: any exponent that overflows parses back to it
  if (!Number.isFinite(value)) return value > 0 ? "1e999" : "-1e999";
  return String(value);
}

/** An operand of AND or OR: a nested group keeps its parentheses. */
function operandDsl(node: AstNode): string {
  return node.type === "bool" ? `(${toDsl(node)})` : toDsl(node);
}

export function toDsl(node: AstNode): string {
  switch (node.type) {
    case "comparison":
      return `${node.field} ${node.op} ${literal(node.value)}`;
    case "in":
      return `${node.field} IN (${node.values.map(literal).join(", ")})`;
    case "not":
      return `NOT (${toDsl(node.operand)})`;
    case "bool":
      return node.operands.map(operandDsl).join(` ${node.op} `);
  }
}

/** Top-level AND clauses of a query, ready to be joined by AND, or [] when the shape (single clause,
 *  OR at the top, parse error) makes a per-clause funnel meaningless. */
export function topLevelClauses(query: string): string[] {
  try {
    const ast = parse(query);
    if (ast.type === "bool" && ast.op === "AND") return ast.operands.map(operandDsl);
  } catch {
    // an unparsable query already shows its own error elsewhere
  }
  return [];
}
