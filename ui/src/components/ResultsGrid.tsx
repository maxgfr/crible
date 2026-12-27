// FR-007 — the results grid: TanStack Table, engine-sorted columns (the sort
// travels to DuckDB, never a client-side sort of one page), dense monospaced
// numerals, score coloring, symbol links + row click open the company drawer.
// Memoised: up to 500 rows × N cells must not re-render on every keystroke
// in the query bar — App keeps every prop referentially stable.

import {
  createColumnHelper,
  flexRender,
  getCoreRowModel,
  useReactTable,
} from "@tanstack/react-table";
import { memo, useLayoutEffect, useMemo, useRef } from "react";
import { fieldLabel } from "../data/field-catalog";
import { formatCell } from "../format";
import { ZeroDiagnosis } from "./ZeroDiagnosis";

type Row = Record<string, unknown>;

interface Props {
  rows: Row[];
  columns: string[];
  selected?: string | null;
  onSelect: (symbol: string) => void;
  /** engine sort: "-field" descending, "field" ascending, null unsorted */
  sort?: string | null;
  onSort?: (column: string) => void;
  /** permalink for a symbol's drawer (keeps the current screen in the URL) */
  hrefFor?: (symbol: string) => string;
  /** the query that produced these rows — powers the zero-result funnel */
  query?: string;
  /** set when these rows are the main listings only: runs it over all */
  onAllListings?: () => void;
  page?: number;
}

function ariaSort(sort: string | null | undefined, column: string): "ascending" | "descending" | undefined {
  if (sort === column) return "ascending";
  if (sort === `-${column}`) return "descending";
  return undefined;
}

const helper = createColumnHelper<Row>();
const defaultHref = (symbol: string) => `#/company/${encodeURIComponent(symbol)}`;

export const ResultsGrid = memo(function ResultsGrid({
  rows, columns, selected, onSelect, sort, onSort, hrefFor, query, onAllListings, page,
}: Props) {
  const linkFor = hrefFor ?? defaultHref;
  const tableColumns = useMemo(
    () =>
      columns.map((name) =>
        helper.accessor((row) => row[name], {
          id: name,
          header: fieldLabel(name),
          cell: (info) => {
            const value = info.getValue();
            if (name === "symbol" && value !== null && value !== undefined) {
              const symbol = String(value);
              // a real link: keyboard-reachable, middle-clickable, honest URL
              return (
                <a className="symlink" href={linkFor(symbol)} onClick={(event) => event.stopPropagation()}>
                  {symbol}
                </a>
              );
            }
            const { text, className, flag } = formatCell(name, value);
            if (name === "name") {
              // compact identity column: truncate, full name on hover —
              // the numbers are what the grid is for
              return (
                <span className="cell-name" title={text}>
                  {text}
                </span>
              );
            }
            return (
              <span className={className}>
                {text}
                {flag && <span className="cell-flag">{flag}</span>}
              </span>
            );
          },
        }),
      ),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [columns.join("|"), linkFor],
  );

  // another page, order or query starts at its first row. Not a page read
  // again with one more column: those are the same rows
  const wrapRef = useRef<HTMLDivElement>(null);
  const allListings = onAllListings === undefined;
  useLayoutEffect(() => {
    if (wrapRef.current) wrapRef.current.scrollTop = 0;
  }, [query, sort, page, allListings]);

  const table = useReactTable({
    data: rows,
    columns: tableColumns,
    getCoreRowModel: getCoreRowModel(),
  });

  if (!rows.length) {
    return (
      <div className="grid-wrap">
        <p className="meta">
          No matching rows — loosen a clause, or check coverage in the{" "}
          <a href="#/status">Status view</a>.
        </p>
        {onAllListings && (
          <p className="meta">
            Only the main listing of each company was screened.{" "}
            <button type="button" onClick={onAllListings}>
              Screen all listings
            </button>
          </p>
        )}
        {query ? <ZeroDiagnosis query={query} mainOnly={onAllListings !== undefined} /> : null}
      </div>
    );
  }

  return (
    <div className="grid-wrap" ref={wrapRef}>
      <table className="results">
        <thead>
          {table.getHeaderGroups().map((headerGroup) => (
            <tr key={headerGroup.id}>
              {headerGroup.headers.map((header) => {
                const name = header.column.id;
                const direction = ariaSort(sort, name);
                return (
                  <th key={header.id} aria-sort={direction}>
                    <button
                      type="button"
                      className="th-sort"
                      onClick={() => onSort?.(name)}
                      title={`Sort by ${fieldLabel(name)} (${name})`}
                    >
                      {flexRender(header.column.columnDef.header, header.getContext())}
                      {direction === "ascending" ? " ↑" : direction === "descending" ? " ↓" : ""}
                    </button>
                  </th>
                );
              })}
            </tr>
          ))}
        </thead>
        <tbody>
          {table.getRowModel().rows.map((row) => (
            <tr
              key={row.id}
              className={String(row.original.symbol) === selected ? "selected" : undefined}
              onClick={() => onSelect(String(row.original.symbol))}
            >
              {row.getVisibleCells().map((cell) => (
                <td key={cell.id}>{flexRender(cell.column.columnDef.cell, cell.getContext())}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
});
