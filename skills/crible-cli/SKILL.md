---
name: crible-cli
description: Screen stocks by fundamentals with the crible CLI, compare a company with its peers, and manage a Crible dataset, its prices, snapshot and site export. Use only when the user explicitly asks for crible-cli or for a Crible screen, dataset or publishing task.
---

# crible

`crible` filters a local snapshot of company fundamentals, one row per symbol (its latest fiscal period), with a small query language. It needs no API key. Your answer comes from what the command printed: give the query you ran, the number of matches and the date of the prices (`price_asof`), and do not complete a missing figure from memory.

In a clone of the repository, prefix every command with `uv run` (`uv sync` once). Elsewhere, install it with `brew install maxgfr/tap/crible` or `uv tool install git+https://github.com/maxgfr/crible`, and name the data directory in **every** command, before the subcommand: the default is `./data` under the current directory, and a variable you export (`CRIBLE_DATA_DIR`) may be gone at your next command. Examples omit it.

```bash
crible --data-dir ~/.crible-data bootstrap --light    # first run: 170 MB, under a minute. Later: updates, or says it is up to date
crible --data-dir ~/.crible-data screen "piotroski_f >= 7" --sort -composite_rank --listings main
```

Run `bootstrap --light` at the start of a task: it is free when nothing changed, and the dataset is published every night. If it refuses because the directory already contains a dataset, that one is the user's: screen it as it is when `crible status` says `"snapshot": true`, else use another directory. `status` also gives the age of the prices.

## Query

```bash
crible search airbus               # the symbol of a company, its main listing first
crible company AIR.PA              # its main figures over the fiscal periods
crible company AIR.PA revenue roic # those fields
crible fields                      # every column you can use, with its type
crible presets                     # ready-made screens and their query
crible screen "piotroski_f >= 7 AND country IN ('FR','DE')" --sort -composite_rank --listings main --limit 20
crible screen --preset quality --listings main --format json --columns name,roic,cap_eur,price_asof
crible stats --symbol AIR.PA roic gross_margin --listings main   # its value and percentile among its peers
crible export "altman_z > 2.99" --out results.csv      # up to 10,000 rows
```

- `field op value` with `> >= < <= = !=` or `IN (…)`, joined by `AND`, `OR`, `NOT` and parentheses. Strings are quoted (`'FR'`), numbers and `true` or `false` are bare. Exclusion is `NOT sector IN ('Financials')`: `NOT IN` does not exist. An empty query means no filter.
- `--listings main` keeps one row per company, as the site does. Without it, a company comes once per exchange. Use it for every list of companies and every `stats`, not to look up one symbol. Only a dataset older than the `main_listing` column refuses it.
- `--sort` takes `-field` for descending, and several fields separated by commas.
- The table shows the fields of the query and of the sort; `--columns a,b` chooses them. **Always pass `--columns` with `--format csv` or `json`**, which print the 300 columns otherwise (10 kB a row). Every format stops at 50 rows unless you pass `--limit`; the CSV does not say the total.
- There are no aliases: `roe`, `pe` and `per` do not exist. P/E is `price_to_earnings_ratio`, ROE is `return_on_equity`, dividend yield is `weighted_dividend_yield`. An unknown field fails with the closest name; `crible fields | grep margin` finds the others.
- 0 rows does not prove that no company matches: loosen one clause at a time (`--limit 0` only counts), and check that the field is filled for that country.

## What the fields mean

`crible fields` has the complete list; [INDICATORS.md](https://github.com/maxgfr/crible/blob/main/docs/INDICATORS.md) (`docs/INDICATORS.md` in a clone) has each formula and its limits. What is easy to get wrong:

- **Ratios, growth and returns are decimals**: 15 % is `0.15`. `<field>_growth` is year on year, `*_cagr_3y` is compound.
- **A missing value never matches**, under `NOT` either. Nothing is estimated. `missing_inputs` and `rank_missing_pillars` say what was missing.
- **An extreme value is often a one-off or a unit error of the source** (a P/E of 2, a net margin of 300 %): look at the company over its periods before you recommend it, and say so.
- **An empty `market_cap` on a receipt means its ratio is not known**: use the company's own listing.
- **Amounts are in the company's reporting currency.** To compare sizes between countries, use the columns in euros: `cap_eur` for the market capitalisation, `revenue_eur`, `net_income_eur`, `total_assets_eur`, `total_equity_eur`.
- **Identity**: `country` is ISO-2 in capitals; `region` is `'europe'`, `'us'` or `'world'`; `sector` is GICS-like (`'Information Technology'`, `'Health Care'`). `primary_listing` is one per ISIN and is not the main listing: a receipt and its share both have one.
- **Ranks** (`composite_rank`, `quality_rank`, `value_rank`, `momentum_rank`, `magic_formula_rank`) are percentiles from 0 to 100, higher is better, within the region and sector, or within the whole snapshot when that group is too small.

| Field | Reading |
|---|---|
| `piotroski_f` | 0 to 9, 7 and more is strong |
| `altman_z` | above 2.99 safe, below 1.81 distress |
| `altman_z_double_prime` | above 2.6 safe, below 1.1 distress; prefer it outside manufacturing |
| `beneish_m` | above **-1.78** possible earnings manipulation, so clean is `< -1.78` |
| `zmijewski_score`, `ohlson_o` | above 0 distress |
| `montier_c` | 0 to 6 warning signs, 1 or less is clean |
| `dechow_f` | below 1 normal, 1.85 and more substantial misstatement risk |
| `mohanram_g` | partial, 0 to 6: 6 of the paper's 8 signals, so no published threshold applies |
| `peg_ratio` | positive only, 1 or less is cheap for its growth |
| `rule_of_40` | 0.4 and more passes |
| `roic`, `croic` | after-tax profit, or free cash flow, over invested capital; `return_on_invested_capital` was removed |
| `net_share_issuance` | above 0 dilutes, below 0 buys back |
| `sloan_accruals`, `ev_to_fcf`, `cash_conversion_cycle` (days) | lower is better |
| `net_operating_assets` | lower is leaner, 1.2 and more is a bloated balance sheet |
| `cash_runway_years` | cash over negative free cash flow (heavy investment counts), below 1 is a warning |
| `net_cash_to_market_cap` | below 0 is net debt |
| `ttm_*`, `price_to_earnings_ttm`, `price_to_sales_ttm`, `ttm_fcf_yield` | the last four quarters, empty for companies without separate quarters |
| `return_6m`, `return_12_1`, `high_52w_proximity`, `volatility_1y` | from prices; `return_12_1` skips the last month, `high_52w_proximity` is 1 at the high |

## Run a dataset

To compute, crawl or publish, the complete dataset is needed: `crible bootstrap` downloads 2 GB, unpacks to 4.5 GB and takes at least 15 minutes, so tell the user first. It adds the price series, and takes the place of a light one. After any change of raw data, `crible compute` rebuilds the ratios, the ranks and the snapshot.

**These replace or delete the user's data: run them only when the user asked for it.** `bootstrap --force` replaces all of a complete dataset, crawled data and imported prices included; the old one stays until the new one is complete. Asking for the published dataset is not asking for this: say what would be lost and offer another `--data-dir`. `clean` deletes it, with `--yes` without asking.

```bash
crible ingest --bootstrap                   # load the list of companies, once (not the dataset)
crible ingest --once --limit 50             # one crawl cycle; --symbols OVH.PA,MC.PA for chosen ones
crible ingest --loop                        # continuous crawl
crible refresh --deadline 9000              # one bounded pass with the audited sources (SEC, ESEF)
crible import-prices huggingface            # US prices; tradingview for the world, or a Stooq zip
crible compute
crible export-site --out site-data          # the files of the hosted screener; refuses a thin snapshot
```

- `refresh --max-minutes N` limits the whole run and still computes and publishes; partial work resumes at the next one. `--edgar-bulk` downloads about 1.4 GB more.
- `export-site` writes `inventory.json`, the digests of its files. Publish the files of one export together: a publish refuses a mix of two.
- `docker compose up` runs the crawl and compute loop as a service.
- `stooq-download <code> --import` fetches a bulk archive that Stooq protects with a CAPTCHA, which the command solves itself (it needs the `captcha` extra). Run it only when the user asks for that source; the archive can also be downloaded by hand from stooq.com/db/h/.

## As an MCP server

`crible mcp` serves the same screens over stdio, read-only: `screen`, `search`, `company`, `stats`, `fields`, `presets`, `prices`, `status`. `prices` needs the complete dataset. Set `CRIBLE_DATA_DIR` and register it with the host's own command, for example `claude mcp add crible -e CRIBLE_DATA_DIR=$HOME/.crible-data -- crible mcp`. Codex and OpenCode take `--env` instead of `-e`.
