// The fields a DSL query references — the auto fallback that surfaces a
// screen's inputs as grid columns (custom presets, hand-typed queries,
// permalinks). Reuses the golden-locked tokenizer, never the parser's
// grammar; malformed DSL yields [] — the compiler owns error reporting.

import { tokenize } from "./parser";

// a query on one of these is about listings, not companies
const LISTING_FIELDS = new Set(["symbol", "isin", "exchange", "main_listing", "primary_listing"]);

/** Whether the query picks listings itself (symbol = 'SAP', exchange = …):
 *  keeping only the main ones on top of it would hide what it asks for. */
export function namesListings(dsl: string): boolean {
  return fieldsInQuery(dsl).some((field) => LISTING_FIELDS.has(field));
}

export function fieldsInQuery(dsl: string): string[] {
  try {
    const seen = new Set<string>();
    for (const token of tokenize(dsl)) {
      // true and false are values, whatever their case: no field has the name
      if (token.kind === "FIELD" && !/^(true|false)$/i.test(token.value)) seen.add(token.value);
    }
    return [...seen];
  } catch {
    return [];
  }
}
