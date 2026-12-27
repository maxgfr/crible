// The shell on the hosted screener (static mode): only the columns on screen
// are read, and a first load that failed can be started over in full.

import { fireEvent, render, screen as rtl, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ScreenResponse } from "../data/types";

const COMPANY: Record<string, unknown> = {
  symbol: "AIR.PA", name: "Airbus", country: "FR", sector: "Industrials", market_cap: 1_000_000_000,
};
const mocks = vi.hoisted(() => ({ screen: vi.fn() }));
vi.mock("../data", async (original) => ({
  ...(await original<typeof import("../data")>()),
  STATIC_MODE: true,
  screen: mocks.screen,
  restart: async () => {},
  fields: async () => [{ name: "market_cap", type: "number" }],
  status: async () => ({ universe: 8, snapshot: true }),
  presets: async () => [],
  manifest: async () => null,
}));

import App from "../App";

/** Like the real client: a row holds the columns asked for, no other. */
const readOnlyAsked = async (
  _q: string, _sort: string | null, page: number, _size: number, columns: string[],
): Promise<ScreenResponse> => ({
  rows: [Object.fromEntries(Object.entries(COMPANY).filter(([name]) => columns.includes(name)))],
  total: 1,
  page,
  tookMs: 1,
});

beforeEach(() => {
  localStorage.clear();
  window.location.hash = "#/";
  mocks.screen.mockReset();
  mocks.screen.mockImplementation(readOnlyAsked);
});

describe("a column added to the screen", () => {
  const toggle = () => fireEvent.click(rtl.getByRole("checkbox", { name: "market_cap" }));
  const shown = () => document.querySelector("tbody td:last-child")?.textContent;

  it("is read again when it was removed and the screen ran without it", async () => {
    render(<App />);
    await rtl.findByText("AIR.PA");
    fireEvent.click(rtl.getByRole("button", { name: /^Columns/ }));
    await waitFor(() => rtl.getByRole("checkbox", { name: "market_cap" }));
    toggle();
    await waitFor(() => expect(shown()).toMatch(/^1/));

    toggle();
    const before = mocks.screen.mock.calls.length;
    fireEvent.click(rtl.getByTitle(/\(name\)/));
    await waitFor(() => expect(mocks.screen.mock.calls.length).toBe(before + 1));
    await rtl.findByText("AIR.PA");

    toggle();
    await waitFor(() => expect(shown()).toMatch(/^1/));
  });

  it("is asked for once, not for ever, when it cannot be read", async () => {
    render(<App />);
    await rtl.findByText("AIR.PA");
    fireEvent.click(rtl.getByRole("button", { name: /^Columns/ }));
    await waitFor(() => rtl.getByRole("checkbox", { name: "market_cap" }));
    const before = mocks.screen.mock.calls.length;
    mocks.screen.mockRejectedValue(new Error("unreadable"));
    toggle();
    await rtl.findByText(/unreadable/);
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(mocks.screen.mock.calls.length).toBe(before + 1);
  });
});
