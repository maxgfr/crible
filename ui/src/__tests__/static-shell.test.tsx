// The shell on the hosted screener (static mode): only the columns on screen
// are read, and a first load that failed can be started over in full.

import { fireEvent, render, screen as rtl, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { EngineError, type ScreenResponse } from "../data/types";

const COMPANY: Record<string, unknown> = {
  symbol: "AIR.PA", name: "Airbus", country: "FR", sector: "Industrials", market_cap: 1_000_000_000,
};
const mocks = vi.hoisted(() => ({ screen: vi.fn(), down: false }));
const unlessDown = async <T,>(value: T): Promise<T> => {
  if (mocks.down) throw new Error("HTTP 500");
  return value;
};
vi.mock("../data", async (original) => ({
  ...(await original<typeof import("../data")>()),
  STATIC_MODE: true,
  screen: mocks.screen,
  restart: async () => {},
  fields: async () => [{ name: "market_cap", type: "number" }],
  status: () => unlessDown({ universe: 8, snapshot: true }),
  presets: () => unlessDown([{ id: "strong", name: "Strong", description: "d", dsl: "piotroski_f >= 7" }]),
  manifest: () => unlessDown({ schema: 2, snapshot_symbols: 43_485 }),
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
  mocks.down = false;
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

describe("a first load that failed", () => {
  it("comes back whole on Try again: status, coverage and presets too", async () => {
    mocks.down = true;
    mocks.screen.mockRejectedValue(new EngineError("network", "HTTP 500"));
    render(<App />);
    await rtl.findByRole("button", { name: "Try again" });
    expect(await rtl.findByText(/status unavailable/)).toBeInTheDocument();

    mocks.down = false;
    mocks.screen.mockImplementation(readOnlyAsked);
    fireEvent.click(rtl.getByRole("button", { name: "Try again" }));
    await rtl.findByText("AIR.PA");
    expect(await rtl.findByText(/universe 8/)).toBeInTheDocument();
    expect(rtl.getByRole("note")).toHaveTextContent("43,485");
    fireEvent.click(rtl.getByRole("button", { name: "Presets" }));
    expect(rtl.getByText("Strong")).toBeInTheDocument();
  });

  it("does not send a visitor to an API service that does not exist", async () => {
    mocks.down = true;
    window.location.hash = "#/status";
    render(<App />);
    expect(await rtl.findByRole("alert")).toHaveTextContent(/could not be downloaded/);
    expect(document.body).not.toHaveTextContent(/api/i);
  });
});
