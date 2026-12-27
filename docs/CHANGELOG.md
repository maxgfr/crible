# Changelog

## Unreleased — 2026-12-27 (your own storage)

- **Saved presets can be kept on a storage of your own**, and shared between devices: GitHub,
  GitLab, Codeberg, S3, WebDAV or a folder of yours, encrypted on the device first by localkeep.
  Set up from the presets menu; off by default, and nothing of it is loaded until then.
- **A saved preset that cannot be read stays where it is** when another one is saved or deleted,
  and the menu follows what another tab changes.
- **Replacing a preset you opened** keeps what changed elsewhere since, and asks first when that
  is the very thing you changed.

## Unreleased — 2026-12-27 (whose earnings, whose debt)

- **Upgrade before you compute.** A dataset crawled by this version marks the debts that no
  total can be worked out of (`DebtUnsettled` in the raw files). An older `crible compute` on it
  ignores the mark and publishes a total debt that leaves the loans out. Reading, screening and
  the published snapshot are not concerned.
- **The earnings of a share are those of the common stock**: EPS, P/E, earnings yield, PEG,
  Graham number, payout, coverage, dividend yields and P/E (TTM) no longer count what goes to
  the preferred shares or to another class, when the source tells them and its own EPS agrees
  (`docs/INDICATORS.md` §21). Fannie Mae had a P/E of 1.5. ROE, margins and scores do not change.
- **The reported EPS is believed when something else says the same** (Norwegian savings banks,
  Brookfield Infrastructure Partners), and there is no P/E where it contradicts every income
  that is known. American dividends are the year's total, not a distribution declared after it
  (Annaly), and those of the common stock are set against its own income.
- **Nothing of the company that had a ticker before** is read for the next one from the day it
  changes hands: statements, quotes, bars, splits and cap census (`docs/DATA-SOURCES.md`).
  `issuers.parquet` has three new columns; an older file is still read. Engine schema 29.
- **The SEC files of an older parser are read again** by the next nightly run
  (`docs/DATA-SOURCES.md`).

## Unreleased — 2026-11-10 (cash & balance-sheet quality, audit)

- **Seven indicators, all from fields already collected** (no new source): `croic`,
  `net_operating_assets` (Hirshleifer et al. 2004 balance-sheet bloat), `cash_runway_years`,
  `sustainable_growth_rate` (Higgins), `gross_margin_stability` (Gray & Carlisle),
  `net_cash_to_market_cap` and `ev_to_fcf` — formulas, reading and caveats in
  `docs/INDICATORS.md` §27–33. Engine schema 13.
- **Four presets**: Cash compounders, Net cash value, Short cash runway, Bloated balance sheet.
- **Values that change on the next compute** (engine schema 13 rebuilds every row once):
  `shareholder_yield` is NULL across a split or unit change; Ohlson O reads total assets in
  millions (it was ~5.6 too low, so `O < 0` passed almost everyone); `net_debt_to_ebitda`
  exists without a price; a split dated a day apart by two sources counts once; the price is
  the newest positive close.
- **Incremental compute follows reference data**: a row is rebuilt when the FX rates, the
  listing or statements' currency, the split events or the warrant census it was built with
  move — on the published dataset 4,417 market caps and 1,141 reporting currencies were stale.
- **Ingest robustness**: the 429 breaker and SIGTERM are honoured everywhere (targeted
  crawls, backoff and budget waits, price-refresh hangs); a ticker containing `429` is no
  rate limit; atomic budget state; one compute at a time per data directory; a stray file,
  a budget below one fetch or an oversized download no longer breaks a run; the quote
  currency survives a price refresh; CVM keeps the latest refiling; a dead ESEF filing is
  not refetched; EDGAR fetches an issuer's facts once for all its share classes.
- **Faster API**: a full screen page ~16× faster to serve, `stats` ~2.3× faster.
- **UI**: the CSV export stays in the app and says when it was cut at 10,000 rows; a
  permalink without a sort always reads the default order; a corrected URL runs after a
  failed screen; races in the company drawer, corrupt saved presets, a manifest missing a
  field and `constructor`-like field names no longer break the app; static search is literal.
- **`crible clean`** trusts only files crible writes and follows a symlinked data dir.

## Unreleased — 2026-07-17 (keyless-only)

- **Keyed sources removed — crible is now 100% keyless by contract.** The two
  free-key opt-ins that shipped on 2026-07-16 (EDINET/Japan, OpenDART/Korea)
  are gone: providers, enrich cycles, `--edinet-days`/`--dart-limit` flags,
  CI secrets and compose passthrough. No secret may ever gate a data stage;
  JP/KR fundamentals come from the scraped tier only. Rationale recorded in
  `docs/DATA-SOURCES.md` § Rejected.

## Unreleased — 2026-07-15 (v3: synthesis & charts, TTM v2, MCP)

- **Deterministic synthesis at the top of the company drawer** — the
  composite-rank hero with five percentile rank bars and a Piotroski
  sparkline, per-family verdict counters (solvency & forensics / value /
  cash) and up to six attention points with in-drawer jump buttons — all
  computed from the single `verdictKind` threshold table, never generated.
- **Hand-rolled trend charts** — Revenue (bars), Net income & FCF and Margins
  (lines) under the Statements table; one scale per chart, null = honest gap,
  per-period hover tooltips; three new `--color-series-*` tokens validated by
  the dataviz six-checks script on both themes.
- **TTM v2 — audited quarters** — `edgar.facts_to_frames` emits DISCRETE
  70–100-day quarterly frames (10-Qs + the Q4 re-reported inside 10-Ks; YTD
  dropped, never differenced); the snapshot prefers audited quarters over
  scraped and never mixes sources in a window.
- **Audited reach** — EDGAR concept map gains short-term investments (Dechow
  inputs on reconciled symbols) and the pretax-income tags (EBIT derivation →
  Altman x3 / Greenblatt / interest coverage for audited-only US symbols).
- **3-year CAGR columns** (`revenue_cagr_3y`, `net_income_cagr_3y`) — the
  smoothed trajectory as filterable columns; `peg_ratio` now divides by
  exactly the published earnings CAGR. Engine schema 7.
- **MCP server** — `crible mcp` serves a read-only stdio tool surface
  (`screen`/`fields`/`presets`/`company`/`status`) over the shared Runtime;
  registration documented for Claude Code. `mcp` joins the core deps.
- **Docs** — the crible-cli skill catches up (blank query, `--max-minutes`,
  the v2/v3 indicator families, the uv install path, MCP); the stale home
  copy documenting the removed `demo-refresh` is replaced.

## Unreleased — 2026-07-15 (v2: indicators, pipeline hardening, coverage)

- **Six quick-win indicators** — cash conversion cycle + operating cycle
  (reflection-wired from the published DIO/DSO/DPO), dividend payout, ROIC,
  Rule of 40, Sloan accruals, PEG (3y CAGR), shareholder yield. Presets:
  rule-of-40, garp, shareholder-yield, low-accruals.
- **Momentum trio behind ONE rule** — `compute/momentum.py` is now the single
  implementation of every price feature (the TODO's triple-duplicated 6-month
  rule is dead, parity golden at 1e-12): new `return_12_1` (Jegadeesh-Titman),
  `high_52w_proximity`, `volatility_1y`. `momentum_rank` deliberately stays on
  `return_6m` this release (documented).
- **Two new scores** — Mohanram G (explicitly partial 6/8 — no R&D/advertising
  in the canonical vocabulary; peer-median machinery shared with FR-015) and
  Dechow F (2011 Model 1 accounting core; published cutoffs F ≥ 1 / ≥ 1.85).
- **TTM v1** — the crawled quarterly statements finally feed something: last
  four clean quarters (240–300-day span guard) summed onto the latest row +
  P/E·P/S·FCF-yield (TTM). EDGAR 10-Q extraction is the named v2.
- **Coverage unlocked** — the ESEF sweep was amnesiac (its freshness table
  never traveled in the published dataset) and re-fetched the same newest ~100
  filings every night: freshness now re-seeds from the raw layer, the sweep
  limit rises to 1,500/night (the ~8,850 matched EU listings land in days).
  Idempotent raw writes keep incremental compute O(changed) under the nightly
  EDGAR bulk; the Yahoo crawl goes cap-class-first within each region.
- **Release pipeline hardened** — import-prices gets its own concurrency group
  (a queued dispatch silently evicted the pending nightly on 2026-07-15);
  post-publish single-generation verification + orphan-shard prune; failure
  beacon (labeled GitHub issue); `crible refresh --max-minutes` whole-run
  guard (enrichment yields, compute+publish always run); nightly at 23:47 UTC;
  per-region coverage in the manifest and the banner.
- **Blank default query** — the first paint screens the whole covered
  universe sorted by `-composite_rank` instead of a hidden Piotroski filter.
- Engine schema version now guards the restored base cache (new columns force
  exactly one full rebuild). Snapshot: 285 columns.

## Unreleased — 2026-07-15 (UI pass: presets → columns, drawer, shell)

- **A preset pick surfaces its indicators** — every shipped preset carries a
  curated `columns` set (published through `/api/presets` and `presets.json`);
  picking one swaps the grid to identity + curated columns. Custom presets,
  hand-typed queries and permalinks fall back to the DSL itself: the fields a
  query references (tokenizer-extracted) union into the visible columns after
  every successful screen. A test locks the invariant that a preset can never
  hide the metric it filters on.
- **Company drawer: colored verdicts + missing sections + resizable** — the
  grid's verdict grammar (colors + non-color ✓/✗/! glyphs) moves to a shared
  `ui/src/format.ts` and now applies inside the drawer (headline scores, rank
  pillars, value rows), extended with the published value-toolkit thresholds
  only (Graham MoS, NCAV/mktcap, FCF conversion, dividend cover). Two sections
  the engine computed but never showed are in: **Cash quality** and **Key
  ratios** (valuation / profitability / balance). The drawer is resizable — an
  Expand/Shrink toggle plus a left-edge drag handle (keyboard: arrow keys),
  both persisted.
- **Shell cleanups** — the header company search spans the topbar (was a fixed
  180px box); the theme control is a segmented three-way choice (auto / light
  / dark — the old cycle could never reach all three); the Providers tab is
  merged into Status as a section (`#/providers` permalinks redirect).
- **Dead columns retired** — the 12 price-based ratios' always-NaN `_growth`
  companions and the `net_current_asset_value` duplicate of `ncav` are no
  longer generated (engine) nor offered (UI picker/autocomplete denylist while
  old published data lingers); the incremental base cache is scrubbed so the
  nightly cannot resurrect the old schema. The snapshot is 242 columns.

## Unreleased — 2026-07-15

- **Release-only dataset distribution** — the orphan `data` branch is retired;
  the rolling `data-latest` release is now the only channel. `refresh-data`,
  `import-prices` and `seed-data.sh` restore/publish release assets, the Pages
  deploy attaches the new `site-data.tar.gz` asset, and `crible bootstrap`
  drops its branch fallback. One branch (`main`), no data in git history.
  `publish-data.sh` and the caller-less `publish-prices.sh` are removed —
  `publish-data-release.sh` is the single publisher.
- **Blank query = no filter** — clearing the query (UI, API, CLI) screens the
  full snapshot instead of erroring with `empty query (at position 0)`; the
  DSL grammar itself still rejects empty input (golden-locked).
- **Full indicator preset coverage** — 11 new presets (zmijewski-safe,
  ohlson-safe, montier-clean, top-quality/value/momentum, greenblatt-factors,
  graham-defensive, cash-quality, dividend-safety, all-indicators) so every
  published indicator is one click away; a coverage test locks it in.

## Unreleased — 2026-07-13 (open-data hardening)

- **Automated Stooq bulk download (`crible stooq-download`)** — clears Stooq's
  two anti-bot layers headlessly so the CAPTCHA-gated worldwide price archives
  can be fetched in CI: a pure-Python SHA-256 proof-of-work solver for the
  "verify your browser" wall, then a lightweight ONNX OCR model (`ddddocr`,
  ~85 % first-try, retried) for the 4-char image captcha, validated against
  Stooq's own endpoint. Ships a reusable `crible solve-captcha <img>` command,
  an optional `captcha` extra (keeps core ML-free), a `stooq-download` proof
  workflow, and network-free orchestration tests. `--import` chains straight
  into the existing derived-values distillation. **Wired into the
  `import-prices` workflow**: it now fetches the Stooq worldwide dump
  (`d_world_txt`, best-effort) alongside HuggingFace before recompute/publish,
  so the pipeline gains worldwide coverage in CI.
- **SEC EDGAR provider (FR-016, ADR-0005)** — audited US fundamentals from the
  public-domain companyfacts API, keyless, on its own SEC fair-access budget
  (declared `CRIBLE_SEC_USER_AGENT`, 5 req/s, never the Yahoo bucket). Audited
  US values now outrank scraped ones at reconciliation, symmetric with ESEF.
- **Reconciliation fix** — audited periods are now aligned to the scraped
  period labels of the same fiscal year (`align_periods`). Previously ESEF's
  year labels ("2024") never matched yfinance's dated periods ("2024-12-31"),
  so the audited layer silently never overrode anything; audited-only symbols
  also carried the wrong `provider` provenance. Both fixed, with tests.
- **100 % keyless catalog** — the optional keyed providers (SimFin, FMP,
  EODHD) and the dead Stooq fallback paths were removed (their licenses are
  not open-data compatible; Stooq sits behind an anti-bot wall). The plugin
  seam remains for third-party providers. `docker-compose.yml` now passes no
  key env vars at all — enforced by test.
- **`crible bootstrap` + rolling `data-latest` release (ADR-0006)** — the
  nightly refresh now also uploads the dataset as GitHub Release assets, and
  a new CLI command initializes a self-hosted `data/` from it (release asset
  first, `demo-data` branch fallback; safe tar extraction; never clobbers an
  existing dataset without `--force`). Fresh installs screen with zero crawl.
- **Full query builder in the SPA** — any snapshot column (live schema via the
  new `GET /api/fields`, one shared DESCRIBE in the browser demo), operators
  constrained by field type, AND/OR groups, enum dropdowns for region/sector —
  all composing the same plain, editable DSL into the query bar. Replaces the
  fixed six-filter bar; the grammar and the Python/TS golden parity are
  untouched.
- **Price dumps, distilled (`crible import-prices`)** — no open-licensed
  OHLCV exists, but free dumps do: the HuggingFace daily-price shards (plain
  HTTPS, ~7k US listings, pulled weekly by the nightly) and Stooq bulk
  archives (manual download, worldwide). Only DERIVED values are stored and
  published — close, as-of, 6-month return per symbol — never the series;
  the snapshot falls back to them where the crawl has no bars, giving
  EDGAR-only issuers real P/E, market cap and momentum.
- **ESEF index sweep** — filings.xbrl.org's full index (~25k filings) is
  walked newest-first instead of polling one LEI at a time: every request
  lands on a real audited filing; the EU gisement becomes coverable in weeks.
- **Nightly coverage plateau fixed** — the crawl queue is rebuilt from raw
  filename stamps each run (only raw/ travels in the published dataset), so
  nightlies advance into new symbols instead of re-crawling the same head.
- **SEC 403 on runners fixed** — www.sec.gov requires a contact email in the
  User-Agent; the nightly UA now carries one.
- **EDGAR bulk — the whole US market on the demo (ADR-0005 update)** — the
  nightly now downloads `companyfacts.zip` (1.4 GB, public domain) and ingests
  the audited layer for every resolved US listing (~10k issuers, 8 fiscal
  years of history), instead of 25 per night. Issuers without a Yahoo price
  carry the price-free indicators (Piotroski, Beneish, margins, growth) with
  NULL valuation ratios — never imputed. `crible refresh --edgar-bulk`.
- **Starter filter chips** — the classic screener criteria (market cap, P/E,
  P/B, dividend yield, ROE, debt/equity, margins, growth, scores, ranks,
  region/sector/country) pinned as one-click editable chips on the builder.
- **Auto theme** — the preference becomes auto|dark|light (default auto,
  follows the OS live); the header control cycles flip → back-to-auto.
- **Momentum fix** — the price refresh now fetches one year of daily bars
  (same single request); `return_6m` was permanently NaN on a 5-day window,
  so the momentum rank pillar never computed.
- **Standalone CLI** — `uv tool install git+…` documented and verified, new
  global `--data-dir` option, new `crible fields` command; the repo ships a
  `crible-cli` agent skill (`.claude/skills/`).
- **CI** — the docker job now boots the real image: CLI, `crible bootstrap`
  against the published dataset, and API screening are smoke-tested per push.
- **Docs** — `docs/DATA-SOURCES.md` gains the SEC EDGAR row, the explicit
  yfinance redistribution caveat and the demo-footprint decision; Google
  Finance stays rejected (no API since 2012, redistribution forbidden);
  ADR-0005/0006 added.

## v0.1.0 — 2026-07-13

First public release.

**crible is a self-hosted fundamental stock screener — zero API keys, zero
subscription, forever.** That zero-key contract is CI-enforced: the whole test
suite runs with an empty environment, and every core flow works without any
account or key.

- **Universe**: ~161k equities / 117 countries from FinanceDatabase, searchable
  by symbol or name.
- **Data (all keyless)**: Yahoo via yfinance (rolling, rate-budgeted crawl,
  Europe-first), audited EU figures from filings.xbrl.org (ESEF xBRL-JSON,
  matched through the GLEIF ISIN→LEI file) — audited values outrank scraped
  ones at reconciliation.
- **Scores**: Piotroski F, Altman Z, Beneish M and 150+ ratios, every number
  traceable to its inputs; composite quality/value/momentum percentile ranks
  with peer groups, never imputed.
- **Screening**: one filter DSL compiled to parametrized DuckDB SQL, shared by
  the CLI, the HTTP API and the React SPA — full-universe screens in
  milliseconds.
- **In-browser demo**: the GitHub Pages demo runs the real screener entirely
  client-side — the DSL compiled in TypeScript (golden-locked to the Python
  compiler) executing on DuckDB-WASM over Parquet published by a nightly
  open-data refresh with a last-good guarantee.
- **Deploy**: two-container Docker Compose (`ingest` + `api`), multi-arch
  images (amd64/arm64) on GHCR. Designed for private-LAN self-hosting.

## Earlier

Pre-release development followed a test-first, FR-tagged discipline.
