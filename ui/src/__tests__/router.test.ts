// T-016 — hash router: #/ (screener), #/status (absorbs the old
// #/providers), and the deep-linkable company drawer #/company/:symbol.
// The screener's state travels in the hash query string (#/?q=…&sort=…):
// every screen is a permalink.

import { describe, expect, it } from "vitest";
import { hashFor, parseHash } from "../router";

describe("parseHash", () => {
  it("defaults to the screener", () => {
    expect(parseHash("")).toEqual({ view: "screener", company: null, q: null, sort: null, mainOnly: true });
    expect(parseHash("#/")).toEqual({ view: "screener", company: null, q: null, sort: null, mainOnly: true });
    expect(parseHash("#garbage")).toEqual({ view: "screener", company: null, q: null, sort: null, mainOnly: true });
  });

  it("routes the status view — old #/providers permalinks land there too", () => {
    expect(parseHash("#/status")).toEqual({ view: "status", company: null, q: null, sort: null, mainOnly: true });
    expect(parseHash("#/providers")).toEqual({ view: "status", company: null, q: null, sort: null, mainOnly: true });
  });

  it("deep-links a company drawer over the screener", () => {
    expect(parseHash("#/company/AIR.PA")).toEqual({
      view: "screener", company: "AIR.PA", q: null, sort: null, mainOnly: true,
    });
  });

  it("decodes URI-encoded symbols", () => {
    expect(parseHash("#/company/BRK%2FB")).toEqual({
      view: "screener", company: "BRK/B", q: null, sort: null, mainOnly: true,
    });
  });

  it("keeps a second, unencoded ? inside the query string", () => {
    // a hand-typed #/?q=name = 'what?' lost everything after the second ?
    expect(parseHash("#/?q=name = 'what?'&sort=symbol")).toEqual({
      view: "screener", company: null, q: "name = 'what?'", sort: "symbol", mainOnly: false,
    });
  });

  it("never throws on a malformed escape (#/company/%E0)", () => {
    expect(parseHash("#/company/%E0")).toEqual({
      view: "screener", company: "%E0", q: null, sort: null, mainOnly: true,
    });
  });

  it("restores the screen from the hash query string", () => {
    expect(parseHash("#/?q=piotroski_f%20%3E%3D%207&sort=-composite_rank")).toEqual({
      view: "screener", company: null, q: "piotroski_f >= 7", sort: "-composite_rank", mainOnly: false,
    });
    // a company link keeps the screen that found it
    expect(parseHash("#/company/AIR.PA?q=altman_z%20%3E%202.99")).toEqual({
      view: "screener", company: "AIR.PA", q: "altman_z > 2.99", sort: null, mainOnly: false,
    });
    // q="" is meaningful: blank query = the full snapshot
    expect(parseHash("#/?q=")).toEqual({ view: "screener", company: null, q: "", sort: null, mainOnly: false });
  });
});

describe("hashFor", () => {
  it("is the inverse of parseHash", () => {
    const roundtrip = (route: Parameters<typeof hashFor>[0]) =>
      expect(parseHash(hashFor(route))).toEqual(route);
    expect(hashFor({ view: "screener", company: null, q: null, sort: null, mainOnly: true })).toBe("#/");
    expect(hashFor({ view: "status", company: null, q: null, sort: null, mainOnly: true })).toBe("#/status");
    roundtrip({ view: "screener", company: "BRK/B", q: null, sort: null, mainOnly: true });
    roundtrip({ view: "screener", company: null, q: "piotroski_f >= 7 AND country IN ('FR','DE')", sort: "-roe", mainOnly: false });
    roundtrip({ view: "screener", company: "AIR.PA", q: "altman_z > 2.99", sort: "altman_z", mainOnly: false });
    roundtrip({ view: "screener", company: null, q: "", sort: null, mainOnly: false });
  });

  it("says when a screen is over the main listings only", () => {
    const main = { view: "screener" as const, company: null, q: "roe > 1", sort: null, mainOnly: true };
    expect(hashFor(main)).toBe("#/?q=roe+%3E+1&listings=main");
    expect(parseHash(hashFor(main))).toEqual(main);
    expect(parseHash(hashFor({ ...main, company: "AIR.PA" }))).toEqual({ ...main, company: "AIR.PA" });
    // a link made before the switch existed: every listing, as when it was made
    expect(parseHash("#/?q=roe+%3E+1&sort=-roe").mainOnly).toBe(false);
    expect(parseHash("#/?q=").mainOnly).toBe(false);
    expect(parseHash("#/?sort=symbol").mainOnly).toBe(false);
    const sorted = { view: "screener" as const, company: null, q: null, sort: "symbol", mainOnly: true };
    expect(parseHash(hashFor(sorted))).toEqual(sorted);
    // the front page, and a company opened on its own
    expect(parseHash("#/").mainOnly).toBe(true);
    expect(parseHash("#/company/AIR.PA").mainOnly).toBe(true);
  });

  it("writes q/sort on engines without URLSearchParams.size (Safari < 17)", () => {
    const descriptor = Object.getOwnPropertyDescriptor(URLSearchParams.prototype, "size");
    Object.defineProperty(URLSearchParams.prototype, "size", {
      configurable: true,
      get: () => undefined,
    });
    try {
      expect(hashFor({ view: "screener", company: null, q: "x > 1", sort: "-x", mainOnly: false })).toBe(
        "#/?q=x+%3E+1&sort=-x",
      );
    } finally {
      if (descriptor) Object.defineProperty(URLSearchParams.prototype, "size", descriptor);
    }
  });
});
