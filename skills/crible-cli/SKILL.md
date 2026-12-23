---
name: crible-cli
description: Screen stocks by fundamentals and manage Crible datasets, prices, snapshots, and site publishing. Use only when the user explicitly asks for crible-cli or a Crible screen, dataset, or publishing task.
---

# Run stock screens with the crible CLI

Inside the repo, run every command with `uv run crible …` (run `uv sync` once
if the environment is missing). Outside the repo, crible is an installable
tool — uv auto-provisions the required Python 3.12, and `bootstrap` pulls the
FULL published dataset (zero crawl), so three commands stand up a working
screener anywhere:

```bash
uv tool install git+https://github.com/maxgfr/crible
crible --data-dir ~/.crible-data bootstrap
crible --data-dir ~/.crible-data screen "piotroski_f >= 7" --sort -composite_rank
```

(Alternatives: `brew install maxgfr/tap/crible` on macOS / Linux, or one-shot
`uvx --from git+https://github.com/maxgfr/crible crible …`. Every release also
carries its wheel, for `uv tool install --python 3.12 <wheel URL>` of one exact version.)

The global `--data-dir` option (before the subcommand) selects the dataset
location. Default: `$CRIBLE_DATA_DIR`, else `./data` **relative to the
current directory** — outside the repo, ALWAYS pass `--data-dir` (or export
`CRIBLE_DATA_DIR`) so bootstrap and screen see the same dataset.

## 0. Make sure data exists

```bash
uv run crible status        # universe count, coverage, snapshot present?
```

If there is no snapshot yet, pull the published open dataset instead of
crawling (a 2 GB download, 4.5 GB once unpacked: several minutes on a home
connection — give the command a timeout of at least 15 minutes):

```bash
uv run crible bootstrap     # refuses a data/ that holds any crawled or imported data; --force replaces it
```


## 1. Discover what is filterable

```bash
uv run crible fields              # every column + its type (number|string)
uv run crible presets             # ready-made screens with their editable DSL
```

The field list IS the whitelist: any column it prints can be used in a query.
An unknown field fails with a "did you mean …?" hint when a close match
exists — but there are NO aliases: `roe`, `per`, `pe` do not resolve. Map
finance shorthand to exact names first (`crible fields | grep -i equity`):
P/E → `price_to_earnings_ratio`, ROE → `return_on_equity`,
market cap → `market_cap`, dividend yield → `weighted_dividend_yield`.

## 2. The filter DSL

`field op value`, combined with `AND` / `OR` / `NOT` and parentheses.
Operators: `> >= < <= = != <>` and `field IN (v1, v2, …)`.
Strings are single-quoted: `country = 'FR'`. Numbers are bare: `piotroski_f >= 7`.
**A blank query is valid and means NO filter** — `crible screen "" --sort
-composite_rank` screens the whole covered universe (the hosted UI's default).

```bash
uv run crible screen "piotroski_f >= 7 AND country IN ('FR','DE')" \
  --sort -composite_rank --limit 20
uv run crible screen "return_on_equity > 0.15" --format csv   # csv to stdout
uv run crible screen --preset quality                          # run a preset by id
uv run crible export "altman_z > 2.99 AND price_to_book_ratio < 1.5" --out results.csv
```

`--sort` takes `-field` for descending, `field` (or `+field`) for ascending,
comma-separated for multi-key (`--sort "country,-piotroski_f"`).

## 3. Field semantics you must get right

- **Ratios are decimals, not percent**: ROE 15 % is `return_on_equity > 0.15`.
- **Scores**: `piotroski_f` is 0–9 (≥7 strong); `altman_z` > 2.99 = safe zone,
  < 1.81 = distress; `beneish_m` > **-1.78** flags possible earnings
  manipulation (so `beneish_m < -1.78` selects the clean ones).
- **Distress & forensics (newer)**: `zmijewski_score` and `ohlson_o` < 0 =
  safe (> 0 = modelled distress); `montier_c` counts 0–6 red flags (≤1 clean);
  `dechow_f` < 1 = below-normal misstatement risk, ≥ 1.85 substantial;
  `mohanram_g` is a PARTIAL 0–6 growth-quality score (6 of the paper's 8
  signals — no published cutoff transfers).
- **GARP & cash**: `peg_ratio` (positive-only; ≤ 1 = growth at a reasonable
  price), `rule_of_40` (revenue growth + FCF margin, ≥ 0.4 passes),
  `shareholder_yield` (dividends + net buybacks / market cap),
  `sloan_accruals` (lower/negative is better), `cash_conversion_cycle` (days,
  lower is better — negative means suppliers finance operations).
- **Capital efficiency & dilution**: `roic` (NOPAT / average invested capital,
  equity + debt − cash), `gross_profitability` (gross profit / assets,
  Novy-Marx), `net_share_issuance` (YoY change of the share count: > 0
  dilutes, < 0 = net buybacks), `positive_fcf_years_5y` (0–5),
  `altman_z_double_prime` (Altman Z″ on book equity, no price needed: > 2.6
  safe, < 1.1 distress — prefer it to `altman_z` outside manufacturing).
- **Cash & balance-sheet quality (engine schema 13)**: `croic` (free cash
  flow / the invested capital of `roic`), `net_operating_assets`
  ((debt + equity − cash) / prior-year assets — lower is leaner, ≥ 1.2 is a
  bloated balance sheet), `cash_runway_years` (cash / annual burn, defined
  for cash burners only: < 1 flags), `sustainable_growth_rate` (retained
  earnings / opening equity, Higgins), `gross_margin_stability` (mean / σ of
  the gross margin over up to 8 years, higher is steadier),
  `net_cash_to_market_cap` (cash net of all debt / market cap, < 0 = net
  debt), `ev_to_fcf` (enterprise value / free cash flow, lower is cheaper).
- **Removed**: `return_on_invested_capital` (financetoolkit's formula was not
  a ROIC) — use `roic`.
- **TTM**: `ttm_revenue`/`ttm_net_income`/`ttm_operating_cashflow`/
  `ttm_free_cash_flow` + `price_to_earnings_ttm`/`price_to_sales_ttm`/
  `ttm_fcf_yield` — the last four discrete quarters (crawled symbols +
  audited US issuers reporting discrete 10-Q quarters).
- **Momentum (price-derived, latest period)**: `return_6m`, `return_12_1`
  (12-month skipping the last month), `high_52w_proximity` (1.0 = at the
  52-week high), `volatility_1y` (annualized).
- **Ranks** (`composite_rank`, `quality_rank`, `value_rank`, `momentum_rank`)
  are 0–100 percentiles within region×sector peer groups; `return_6m` is the
  momentum input (decimal).
- **3-year trajectory**: `revenue_cagr_3y` / `net_income_cagr_3y` (compound,
  decimals; `peg_ratio` divides by exactly the latter).
- The list above is a compass, not a catalog — `crible fields` prints every
  filterable column.
- **Identity fields**: `country` is ISO-2 uppercase (`'FR'`), `region` is one
  of `'europe' | 'us' | 'world'`, `sector` is GICS-like
  (`'Information Technology'`, `'Health Care'`, …).
- **Growth**: every fundamental/ratio has a `_growth` companion (YoY decimal),
  e.g. `revenue_growth > 0.10`.
- **NULLs never match**: a company missing an input simply drops out of any
  filter on it — nothing is imputed. `missing_inputs` / `rank_missing_pillars`
  explain why a value is NULL.

## 4. Recipes

```bash
# Quality + value in Europe, best composite first
uv run crible screen "region = 'europe' AND piotroski_f >= 7 AND earnings_yield > 0.08" \
  --sort -composite_rank --limit 25

# Cheap and safe: low P/B, Altman safe zone, no manipulation red flag
uv run crible screen "price_to_book_ratio < 1.5 AND altman_z > 2.99 AND beneish_m < -1.78"

# One company's full detail: filter on symbol
uv run crible screen "symbol = 'AIR.PA'" --format csv

# Where it sits among its peers: each field's p10…p90 over its region×sector,
# its value and percentile (--query sets another peer group; --format json)
uv run crible stats --symbol AIR.PA roic gross_margin price_to_earnings_ratio
```

When a screen returns 0 rows, loosen one clause at a time (coverage is bounded:
`crible status` shows how many companies are crawled) — do not conclude "no
company matches" from a thin dataset.

## 5. Operating crible (managing the data lifecycle)

Every command below is keyless. Pick the path that matches the setup.

**Consume-only (fastest — no crawl):** pull the published open dataset.
```bash
uv run crible bootstrap                 # 2 GB to download; refuses a data/ that holds any data
uv run crible bootstrap --force         # replace it: the old data stays until the new is checked and in place
uv run crible bootstrap --repo owner/name   # pull from a fork's published dataset
```

**Uninstall / start over:** delete the dataset directory (marker-guarded so a
mistyped `--data-dir` never removes an arbitrary folder; re-bootstrap anytime).
```bash
crible --data-dir ~/.crible-data clean          # interactive confirmation
crible --data-dir ~/.crible-data clean --yes    # for scripts
```

**Crawl your own universe:**
```bash
uv run crible ingest --bootstrap        # load the universe from FinanceDatabase (once)
uv run crible ingest --once --limit 50  # one bounded crawl cycle
uv run crible ingest --loop             # continuous crawl loop
uv run crible ingest --once --fetch-gleif   # also mirror GLEIF ISIN→LEI (unlocks audited EU)
```

**Nightly bounded refresh (the real dataset run — audited enrichment):**
```bash
uv run crible refresh --deadline 9000   # keyless pass: ESEF + EDGAR enrich, self-heal GLEIF, mirror ECB FX; prints a JSON report
```
Flags: `--edgar-bulk` (download companyfacts.zip ~1.4 GB and ingest ALL
resolved US issuers), `--fsds-quarters N` (backfill deep US history from the N
most recent SEC FSDS quarters), `--esef-limit` / `--edgar-limit` (per-run
caps, default 25), `--no-fetch-gleif` / `--no-fetch-fx` (skip those steps),
`--max-minutes N` (WHOLE-RUN wall-clock guard: enrichment stages stop early so
compute+publish always run; partial passes resume next run; 0 = unbounded).

**Prices (dump-based, no API):**
```bash
uv run crible import-prices huggingface           # US OHLCV dump, plain HTTPS
uv run crible import-prices path/to/stooq.zip     # worldwide (manual dl from stooq.com/db/h/)
uv run crible import-prices huggingface --max-age-days 1   # skip if imported < 1 day ago
uv run crible stooq-download d_world_txt --import # auto-fetch the captcha-gated Stooq bulk (clears PoW + OCR), then import
uv run crible solve-captcha shot.png              # standalone captcha OCR helper (optional 'captcha' extra)
```
Distillate = last close + as-of date + trailing 6-month return in
`data/prices-latest.parquet`; the windowed series lands in `data/prices/`.

**Rebuild & publish:**
```bash
uv run crible compute                   # build + atomically publish the wide snapshot (incremental: skips the republish when nothing changed)
uv run crible export-site --out site-data --min-symbols 50   # write the static artifacts the hosted screener serves (refuses below --min-symbols), and inventory.json, their digests: a publish refuses files of two exports
```

`docker compose up` runs the continuous crawl+compute loop as a service.
After any raw change, `crible compute` is what refreshes ratios/ranks. Check
`price_asof` in results — staleness is reported honestly, never imputed.

## 6. Use from agents (MCP)

`crible mcp` serves a READ-ONLY MCP tool surface over stdio — `screen`
(the same DSL; blank = whole universe), `fields`, `presets`, `company`,
`stats` (a peer group's distribution and one symbol's percentile), `prices`
(daily bars), `status`. No crawl/refresh tool is exposed. Register it in the active host
after bootstrap, with that host's own MCP command:

```bash
claude mcp add crible -e CRIBLE_DATA_DIR=$HOME/.crible-data -- crible mcp         # Claude Code
codex mcp add crible --env CRIBLE_DATA_DIR=$HOME/.crible-data -- crible mcp       # Codex
opencode mcp add crible --env CRIBLE_DATA_DIR=$HOME/.crible-data -- crible mcp    # OpenCode
```

Any other MCP client runs `crible mcp` over stdio with `CRIBLE_DATA_DIR` set.
