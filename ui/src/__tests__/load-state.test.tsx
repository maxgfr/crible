// The first load on a small device: what is happening is said, a failure says
// why and can be retried, and no failure ever reads as "no matching rows".

import { act, fireEvent, render, screen as rtl, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setBootProgress } from "../data/boot-progress";
import { EngineError, type ScreenResponse } from "../data/types";

const mocks = vi.hoisted(() => ({ screen: vi.fn(), restart: vi.fn(async () => {}) }));
vi.mock("../data", async (original) => ({
  ...(await original<typeof import("../data")>()),
  screen: mocks.screen,
  restart: mocks.restart,
  fields: async () => [],
  status: async () => ({ universe: 8, snapshot: true }),
  presets: async () => [],
}));

import App from "../App";

const PAGE: ScreenResponse = {
  rows: [{ symbol: "AIR.PA", name: "Airbus", country: "FR", sector: "Industrials" }],
  total: 1,
  page: 1,
  tookMs: 1,
};
const pending = () => new Promise<ScreenResponse>(() => {});

beforeEach(() => {
  mocks.screen.mockReset();
  mocks.restart.mockClear();
  setBootProgress(null);
  window.location.hash = "#/";
});
afterEach(() => vi.useRealTimers());

describe("first load", () => {
  it.each([
    ["memory", /ran out of memory/],
    ["network", /could not be downloaded/],
    ["engine", /engine stopped/],
  ] as const)("a %s failure is explained and retried, never « no matching rows »", async (kind, reason) => {
    mocks.screen.mockRejectedValueOnce(new EngineError(kind, "raw detail"));
    render(<App />);
    expect(await rtl.findByRole("alert")).toHaveTextContent(reason);
    expect(rtl.queryByText(/No matching rows/)).toBeNull();

    mocks.screen.mockResolvedValue(PAGE);
    fireEvent.click(rtl.getByRole("button", { name: "Try again" }));
    expect(await rtl.findByText("AIR.PA")).toBeInTheDocument();
    expect(mocks.restart).toHaveBeenCalledTimes(1); // a fresh engine, not the broken one
    expect(rtl.queryByRole("alert")).toBeNull();
  });

  it("keeps the previous results visible when a later screen fails", async () => {
    mocks.screen.mockResolvedValueOnce(PAGE);
    render(<App />);
    await rtl.findByText("AIR.PA");
    mocks.screen.mockRejectedValueOnce(new EngineError("memory", "x"));
    fireEvent.click(rtl.getByTitle(/Sort by .*\(name\)/));
    expect(await rtl.findByRole("alert")).toHaveTextContent(/ran out of memory/);
    expect(rtl.getByText("AIR.PA")).toBeInTheDocument();
  });

  it("a query the engine refuses is not « no matching rows » either", async () => {
    const { DslApiError } = await import("../data/types");
    mocks.screen.mockRejectedValue(new DslApiError({ error: "unknown field 'x'", position: 0, hint: null }));
    render(<App />);
    expect(await rtl.findByText(/unknown field/)).toBeInTheDocument();
    expect(rtl.queryByText(/No matching rows/)).toBeNull();
  });

  it("says what is loading", async () => {
    mocks.screen.mockImplementation(pending);
    render(<App />);
    await waitFor(() => expect(mocks.screen).toHaveBeenCalled());
    act(() => setBootProgress({ step: "engine", loaded: 12_300_000, total: 0 }));
    expect(rtl.getByText(/Loading the query engine — 12 MB unpacked/)).toBeInTheDocument();
    act(() => setBootProgress({ step: "data", loaded: 0, total: 0 }));
    expect(rtl.getByText(/Opening the dataset/)).toBeInTheDocument();
  });

  it("offers to start over when nothing moves for 20 s, and not before", async () => {
    vi.useFakeTimers();
    mocks.screen.mockImplementation(pending);
    render(<App />);
    await act(() => vi.advanceTimersByTimeAsync(15_000));
    act(() => setBootProgress({ step: "engine", loaded: 1e6, total: 0 })); // still moving
    await act(() => vi.advanceTimersByTimeAsync(15_000));
    expect(rtl.queryByRole("button", { name: "Start over" })).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(5_000));
    mocks.screen.mockResolvedValue(PAGE);
    fireEvent.click(rtl.getByRole("button", { name: "Start over" }));
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(mocks.restart).toHaveBeenCalledTimes(1);
    expect(rtl.getByText("AIR.PA")).toBeInTheDocument();
  });
});
