// FR-007 / T-016 — the one-window shell: wordmark · view pills · status
// pill · theme toggle, over the active view (screener / status).
// The company drawer is deep-linked at #/company/:symbol over the screener,
// and the screen itself is a permalink (#/?q=…&sort=…&listings=main): refresh, bookmark
// and share restore the exact query and engine sort. Sorting and paging run
// in the engine — never a client-side sort of one fetched page. Errors keep
// the previous results visible; export downloads the FULL result set of the
// current query (all pages) via /api/screen.csv. Only the LATEST screen
// request may land: an older response arriving late is dropped whole.

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  DslApiError,
  EngineError,
  STATIC_MODE,
  exportCsv,
  fields,
  restart,
  screen,
  status,
  type DslErrorDetail,
  type FieldInfo,
  type ScreenResponse,
  type StatusResponse,
} from "./data";
import { ColumnPicker } from "./components/ColumnPicker";
import { CompanyDrawer } from "./components/CompanyDrawer";
import { CoverageBanner } from "./components/CoverageBanner";
import { FailurePanel, LoadingPanel } from "./components/LoadState";
import { PresetsMenu } from "./components/PresetsMenu";
import { QueryBuilder } from "./components/QueryBuilder";
import { QueryBar } from "./components/QueryBar";
import { ResultsGrid } from "./components/ResultsGrid";
import { SearchBox } from "./components/SearchBox";
import { StatusView } from "./components/StatusView";
import { ThemeToggle } from "./components/ThemeToggle";
import { Wordmark } from "./components/Wordmark";
import { isHiddenField } from "./data/field-catalog";
import { fieldsInQuery, namesListings } from "./dsl/fields";
import { pushQueryHistory } from "./query-history";
import { hashFor, parseHash, useHashRoute } from "./router";
import {
  applyTheme,
  effectiveTheme,
  loadThemePref,
  prefersLight,
  saveThemePref,
  watchSystemTheme,
} from "./theme";

export const DEFAULT_COLUMNS = [
  "symbol", "name", "country", "sector",
  "composite_rank", "piotroski_f", "altman_z", "beneish_m",
  "return_on_equity", "net_profit_margin", "debt_to_equity_ratio",
];
// a preset's curated columns REPLACE the visible set on top of this base
const IDENTITY_COLUMNS = ["symbol", "name", "country", "sector"];
// blank = the whole covered universe (q="" is a real, shareable screen);
// the default sort is the engine's own published blend so the first paint
// reads "every company, strongest composite first" — NULLS LAST sinks
// symbols with missing pillars, and an explicit ?sort= in the URL wins
const DEFAULT_QUERY = "";
// the row cap of one export, both engines (crible.store.EXPORT_LIMIT)
const EXPORT_CAP = 10_000;
const DEFAULT_SORT = "-composite_rank";
export const PAGE_SIZE = 500;
// one shared empty page — a fresh [] per render would defeat the grid's memo
const NO_ROWS: Record<string, unknown>[] = [];

const VIEWS = [
  { view: "screener" as const, label: "Screener", hash: "#/" },
  { view: "status" as const, label: "Status", hash: "#/status" },
];

function FirstRun({ statusData }: { statusData: StatusResponse }) {
  const coverage = statusData.ingest?.coverage_pct ?? 0;
  const crawled = statusData.ingest?.crawled;
  const universe = statusData.ingest?.universe ?? statusData.universe;
  return (
    <div className="grid-wrap">
      <div className="teach firstrun">
        <h3>The first crawl is running</h3>
        <p>
          <strong className="stat">{coverage} %</strong> of the universe covered
          {crawled !== undefined && universe
            ? ` — ${crawled.toLocaleString("en-US")} of ${universe.toLocaleString("en-US")} companies`
            : ""}
          .
        </p>
        <p>
          Screens return rows as soon as the first snapshot publishes, and grow with
          coverage. Watch progress in the <a href="#/status">Status view</a>.
        </p>
      </div>
    </div>
  );
}

export default function App() {
  const [route, navigate] = useHashRoute();
  const [themePref, setThemePref] = useState(() => loadThemePref());
  const [systemLight, setSystemLight] = useState(() => prefersLight());
  const theme = effectiveTheme(themePref, systemLight);
  const [query, setQuery] = useState(() => route.q ?? DEFAULT_QUERY);
  const [ranQuery, setRanQuery] = useState<string | null>(null);
  const [sort, setSort] = useState<string | null>(route.sort ?? DEFAULT_SORT);
  const [page, setPage] = useState(1);
  const [result, setResult] = useState<ScreenResponse | null>(null);
  // one row per company, its main listing, or every listing: what the rows on
  // screen are. The switch, the links, the export and the diagnosis read this
  const mainOnly = result ? result.listings === "main" : route.mainOnly;
  // what the next screen asks for — not always what it gets (a query that names
  // listings, an older dataset). A screen that fails gives back the last value
  // that did not
  const wantMain = useRef(route.mainOnly);
  const keptMain = useRef(route.mainOnly);
  const [error, setError] = useState<DslErrorDetail | null>(null);
  // the browser could not run the screen (memory, network): not a query error
  const [failure, setFailure] = useState<EngineError | null>(null);
  const [running, setRunning] = useState(false);
  const [visibleColumns, setVisibleColumns] = useState<string[]>(DEFAULT_COLUMNS);
  const [statusData, setStatusData] = useState<StatusResponse | null>(null);
  const [statusLine, setStatusLine] = useState("");
  const [fieldInfos, setFieldInfos] = useState<FieldInfo[]>([]);
  // a retry starts over what each part read on its own: remounted, it reads again
  const [reloads, setReloads] = useState(0);
  const [exporting, setExporting] = useState(false);
  // a truncated export says so next to the button (never a silent partial file)
  const [exportNote, setExportNote] = useState<string | null>(null);
  const queryInputRef = useRef<HTMLInputElement>(null);
  // the screen asked for last — what the retry button runs again
  const lastScreen = useRef<[string, string | null, number, string[], boolean]>(
    [query, sort, 1, [], route.mainOnly],
  );
  // the id of the latest screen request — any other response is stale
  const reqId = useRef(0);
  // the q/sort/listings of the URL the app has already acted on: the one it booted on,
  // then every screen that ran, then every URL edit it picked up (ran or not)
  const handledUrl = useRef<{ q: string | null; sort: string; mainOnly: boolean }>({
    q: route.q, sort: route.sort ?? DEFAULT_SORT, mainOnly: route.mainOnly,
  });
  // latest-value refs: callbacks read them without re-memoising per keystroke
  const queryRef = useRef(query);
  queryRef.current = query;
  const visibleRef = useRef(visibleColumns);
  visibleRef.current = visibleColumns;

  useEffect(() => watchSystemTheme(() => setSystemLight(prefersLight())), []);

  useEffect(() => {
    applyTheme(theme);
    saveThemePref(themePref);
  }, [theme, themePref]);

  // The single screening entry point: runs the query in the engine and makes
  // the URL remember the screen (replace — a run is not a history entry).
  // `extraColumns` are columns the caller is about to show (a preset's
  // curated set): static mode only reads what is asked for.
  const runScreen = useCallback(async (
    q: string,
    sortNext: string | null,
    pageNext: number,
    extraColumns: string[] = [],
    main: boolean = wantMain.current,
  ) => {
    const id = ++reqId.current;
    wantMain.current = main;
    lastScreen.current = [q, sortNext, pageNext, extraColumns, main];
    setRunning(true);
    setError(null);
    setFailure(null);
    // a truncation note describes the export of the PREVIOUS screen
    setExportNote(null);
    const wanted = [...new Set([...visibleRef.current, ...extraColumns, ...fieldsInQuery(q)])];
    try {
      const response = await screen(q, sortNext, pageNext, PAGE_SIZE, wanted, main && !namesListings(q));
      // a newer screen was started meanwhile — it owns result, sort, page, URL
      if (id !== reqId.current) return;
      keptMain.current = main;
      const applied = response.listings === "main";
      setResult(response);
      setRanQuery(q);
      handledUrl.current = { q, sort: sortNext || DEFAULT_SORT, mainOnly: applied };
      setSort(sortNext);
      setPage(pageNext);
      pushQueryHistory(q);
      // a screen always surfaces the fields it filtered on (union — never
      // removes what the user picked; chains after a preset's replace)
      setVisibleColumns((prev) => {
        const extra = fieldsInQuery(q).filter((field) => !prev.includes(field));
        return extra.length ? [...prev, ...extra] : prev;
      });
      // sync the URL from the CURRENT hash (never a stale closure): keep the
      // open drawer, and never hijack the status/providers views
      const current = parseHash(window.location.hash);
      if (current.view === "screener") {
        navigate({ ...current, q, sort: sortNext, mainOnly: applied }, { replace: true });
      }
    } catch (err) {
      if (id !== reqId.current) return;
      wantMain.current = keptMain.current;
      if (err instanceof DslApiError) setError(err.detail);
      else if (err instanceof EngineError) setFailure(err);
      else {
        // only a failed fetch (TypeError) means the API is unreachable — an
        // HTTP error already carries the server's own detail
        const hint = err instanceof TypeError ? "is the API reachable?" : null;
        setError({ error: String(err), position: null, hint });
      }
      // previous results intentionally stay visible
    } finally {
      if (id === reqId.current) setRunning(false);
    }
  }, [navigate]);

  // a fresh engine, then the same screen (the one in flight, if any, is
  // superseded like by any newer run)
  const retry = useCallback(async () => {
    setFailure(null);
    setRunning(true);
    await restart().catch(() => {}); // the screen itself reports what fails
    loadFields();
    loadStatus();
    setReloads((n) => n + 1);
    await runScreen(...lastScreen.current);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runScreen]);

  // the screen asked for last, even if it still runs: never an older one
  const showListings = useCallback((main: boolean) => {
    const [q, lastSort, , extraColumns] = lastScreen.current;
    runScreen(q, lastSort, 1, extraColumns, main);
  }, [runScreen]);
  const showAllListings = useCallback(() => showListings(false), [showListings]);

  const run = (dsl?: string, extraColumns?: string[], main?: boolean) =>
    runScreen(dsl ?? query, sort, 1, extraColumns, main);

  const toggleSort = useCallback((column: string) => {
    // like Enter and the pager: a sort click never supersedes the screen in
    // flight (it would re-sort the OLD query and drop the one just run)
    if (running) return;
    const next = sort === `-${column}` ? column : sort === column ? DEFAULT_SORT : `-${column}`;
    runScreen(ranQuery ?? queryRef.current, next, 1);
  }, [running, sort, ranQuery, runScreen]);

  const selectCompany = useCallback(
    (symbol: string) => navigate({ view: "screener", company: symbol, q: ranQuery, sort, mainOnly }),
    [navigate, ranQuery, sort, mainOnly],
  );

  const companyHref = useCallback(
    (symbol: string) => hashFor({ view: "screener", company: symbol, q: ranQuery, sort, mainOnly }),
    [ranQuery, sort, mainOnly],
  );

  const loadStatus = () => {
    status()
      .then((s) => {
        setStatusData(s);
        const universe = s.universe ?? "?";
        const snapshot = s.snapshot ? "snapshot ✓" : "no snapshot yet";
        setStatusLine(`universe ${universe} · ${snapshot}`);
      })
      .catch(() => setStatusLine(STATIC_MODE ? "status unavailable" : "api unreachable"));
  };

  const loadFields = () => {
    fields()
      .then((fs) => setFieldInfos(fs.filter((f) => !isHiddenField(f.name))))
      .catch(() => {});
  };

  useEffect(() => {
    runScreen(route.q ?? DEFAULT_QUERY, route.sort ?? DEFAULT_SORT, 1);
    loadFields();
    loadStatus();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // A hand-edited or history-navigated URL re-runs its screen — a new q, or
  // only a new sort or set of listings. The comparison with the URL already acted on breaks the
  // loop (runScreen writes the same q/sort back via replace); an edit made
  // while a screen runs simply supersedes it (reqId). It is NOT a comparison
  // with the last screen that succeeded: after a failed first screen (unknown
  // field, API down) a corrected URL must still run.
  useEffect(() => {
    if (route.view !== "screener" || route.q === null) return;
    // no sort in the URL means the default order — on a cold load and here
    const wantedSort = route.sort ?? DEFAULT_SORT;
    const handled = handledUrl.current;
    if (route.q !== handled.q || wantedSort !== handled.sort || route.mainOnly !== handled.mainOnly) {
      handledUrl.current = { q: route.q, sort: wantedSort, mainOnly: route.mainOnly };
      setQuery(route.q);
      runScreen(route.q, wantedSort, 1, [], route.mainOnly);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [route.q, route.sort, route.mainOnly]);

  // The Screener pill and the wordmark lead to a bare #/ while the rows stay
  // on screen: put the screen back in the address, or a refresh and a shared
  // link would lose it. Nothing runs, and a query being typed stays.
  useEffect(() => {
    if (route.view !== "screener" || route.q !== null || ranQuery === null) return;
    handledUrl.current = { q: ranQuery, sort: sort || DEFAULT_SORT, mainOnly };
    navigate({ ...route, q: ranQuery, sort, mainOnly }, { replace: true });
  }, [route, ranQuery, sort, mainOnly, navigate]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      const typing =
        target instanceof HTMLInputElement ||
        target instanceof HTMLTextAreaElement ||
        (target instanceof HTMLElement && target.isContentEditable);
      if (event.key === "/" && !typing && route.view === "screener" && !route.company) {
        event.preventDefault();
        queryInputRef.current?.focus();
      }
      if (event.key === "Escape" && route.company) {
        navigate({ ...route, company: null });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [route]);

  // what the picker can offer: the page's own keys plus the schema's field
  // list — static mode projects only the visible columns, so the rows alone
  // no longer describe the whole snapshot
  const availableColumns = useMemo(() => {
    if (!result?.rows.length) return DEFAULT_COLUMNS;
    const names = new Set(Object.keys(result.rows[0]));
    for (const field of fieldInfos) names.add(field.name);
    return [...names].filter((c) => !isHiddenField(c));
  }, [result, fieldInfos]);
  // symbol is the row's identity (and its keyboard path into the drawer) —
  // it stays visible no matter what the picker says
  const columns = useMemo(
    () => [
      "symbol",
      ...visibleColumns.filter((c) => c !== "symbol" && availableColumns.includes(c)),
    ],
    [visibleColumns, availableColumns],
  );

  // static mode: a column picked AFTER (or while) the screen ran was not read —
  // re-read the same page with it once the engine is idle (the API always
  // returns every column). One attempt per column set: a failing re-read must
  // not retry forever. Once nothing is missing the attempt is over: the same
  // column, removed then added again, is read again.
  const rereadFor = useRef("");
  useEffect(() => {
    if (!STATIC_MODE || running || ranQuery === null || !result?.rows.length) return;
    const have = result.rows[0];
    const missing = visibleColumns.filter((c) => !(c in have) && availableColumns.includes(c));
    const key = missing.join(",");
    if (rereadFor.current === key) return;
    rereadFor.current = key;
    if (missing.length) runScreen(ranQuery, sort, page);
  }, [visibleColumns, running, result, ranQuery, sort, page, availableColumns, runScreen]);

  // an older dataset does not know its main listings: nothing to switch
  const hasMain = fieldInfos.some((field) => field.name === "main_listing");
  const byListing = ranQuery !== null && namesListings(ranQuery);

  const firstRun =
    statusData?.snapshot === false && !(result && result.total > 0);

  const totalPages = result ? Math.max(1, Math.ceil(result.total / PAGE_SIZE)) : 1;
  const firstRow = result ? (page - 1) * PAGE_SIZE + 1 : 0;
  const lastRow = result ? Math.min(page * PAGE_SIZE, result.total) : 0;

  return (
    <div className="app">
      <header className="topbar">
        <a className="wordmark-link" href="#/" aria-label="crible — screener">
          <Wordmark />
        </a>
        <nav className="views" aria-label="Views">
          {VIEWS.map((v) => (
            <a
              key={v.view}
              href={v.hash}
              aria-current={route.view === v.view ? "page" : undefined}
            >
              {v.label}
            </a>
          ))}
        </nav>
        <SearchBox
          onPick={(symbol) =>
            navigate({ ...route, company: symbol })
          }
        />
        <span className="status-pill">{statusLine}</span>
        <ThemeToggle pref={themePref} onPref={setThemePref} />
      </header>

      {STATIC_MODE && <CoverageBanner key={reloads} />}

      {route.view === "screener" && (
        <>
          <QueryBar
            value={query}
            onChange={setQuery}
            onRun={() => run()}
            running={running}
            error={firstRun ? null : error}
            inputRef={queryInputRef}
            fields={fieldInfos}
          />
          <QueryBuilder
            fields={fieldInfos}
            onApply={(dsl) => {
              setQuery(dsl);
              run(dsl);
            }}
          />
          <div className="toolbar">
            <PresetsMenu
              key={reloads}
              currentQuery={query}
              activeDsl={ranQuery}
              mainOnly={mainOnly}
              onPick={(preset) => {
                setQuery(preset.dsl);
                // curated columns replace the visible set (identity stays);
                // presets without one fall back to the DSL-union in runScreen
                const curated = preset.columns?.length
                  ? [...new Set([...IDENTITY_COLUMNS, ...preset.columns])]
                  : [];
                if (curated.length) setVisibleColumns(curated);
                // a saved screen keeps its listings; a shipped one has none
                // of its own and follows the switch
                const saved = preset.id.startsWith("custom-") ? preset.listings === "main" : undefined;
                run(preset.dsl, curated, saved);
              }}
            />
            <ColumnPicker
              available={availableColumns}
              visible={visibleColumns}
              onChange={setVisibleColumns}
            />
            {hasMain && (
              <label
                className="listings-switch"
                title={
                  byListing
                    ? "The query names listings: it is run over all of them"
                    : "Off: one row per company, its main listing"
                }
              >
                <input
                  type="checkbox"
                  checked={!mainOnly}
                  disabled={byListing}
                  onChange={(event) => showListings(!event.target.checked)}
                />{" "}
                All listings
              </label>
            )}
            <span className="spacer" />
            {result && !firstRun && (
              <span className="meta">
                {result.total === 0
                  ? "0 rows"
                  : `rows ${firstRow.toLocaleString("en-US")}–${lastRow.toLocaleString("en-US")} of ${result.total.toLocaleString("en-US")}`}
                {" · "}
                {result.tookMs} ms
                {result.hint ? ` · ${result.hint}` : ""}
              </span>
            )}
            {result && !firstRun && totalPages > 1 && (
              <span className="pager" role="group" aria-label="Result pages">
                <button
                  aria-label="Previous page"
                  disabled={running || page <= 1}
                  onClick={() => runScreen(ranQuery ?? query, sort, page - 1)}
                >
                  ‹
                </button>
                <span className="meta">
                  page {page} / {totalPages}
                </span>
                <button
                  aria-label="Next page"
                  disabled={running || page >= totalPages}
                  onClick={() => runScreen(ranQuery ?? query, sort, page + 1)}
                >
                  ›
                </button>
              </span>
            )}
            <button
              disabled={ranQuery === null || !result?.total || exporting}
              onClick={async () => {
                if (ranQuery === null || exporting) return;
                setExporting(true);
                try {
                  const csv = await exportCsv(ranQuery, sort, columns, mainOnly);
                  const url = URL.createObjectURL(csv.blob);
                  const link = document.createElement("a");
                  link.href = url;
                  link.download = csv.filename;
                  link.click();
                  // revoking at once cancels the download in some Firefox
                  // and Safari versions: give the browser time to start it
                  setTimeout(() => URL.revokeObjectURL(url), 60_000);
                  setExportNote(
                    csv.truncatedFrom
                      ? `exported the first ${EXPORT_CAP.toLocaleString("en-US")} of ${csv.truncatedFrom.toLocaleString("en-US")} rows — narrow the query for the rest`
                      : null,
                  );
                } catch (err) {
                  setExportNote(null);
                  setError({
                    error: `export failed: ${err instanceof Error ? err.message : String(err)}`,
                    position: null,
                    hint: "try again — the engine may still be loading",
                  });
                } finally {
                  setExporting(false);
                }
              }}
            >
              {exporting ? "Exporting…" : "Export all results (CSV)"}
            </button>
            {exportNote && (
              <span className="meta export-note" role="status">
                {exportNote}
              </span>
            )}
          </div>
          {firstRun && statusData ? (
            <FirstRun statusData={statusData} />
          ) : failure && !running ? (
            <FailurePanel error={failure} onRetry={retry} />
          ) : result && running ? (
            <LoadingPanel quiet onRetry={retry} />
          ) : null}
          {firstRun ? null : !result ? (
            /* no answer yet, or none at all — never a false "No matching rows" */
            running ? <LoadingPanel onRetry={retry} /> : null
          ) : (
            <ResultsGrid
              rows={result?.rows ?? NO_ROWS}
              columns={columns}
              query={ranQuery ?? undefined}
              selected={route.company}
              onSelect={selectCompany}
              sort={sort}
              onSort={toggleSort}
              hrefFor={companyHref}
              onAllListings={mainOnly ? showAllListings : undefined}
              page={page}
            />
          )}
        </>
      )}

      {route.view === "status" && <StatusView pref={themePref} onPref={setThemePref} />}

      {route.company && (
        <CompanyDrawer
          symbol={route.company}
          onClose={() => navigate({ ...route, company: null })}
        />
      )}
    </div>
  );
}
