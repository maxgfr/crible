# Data sources — the public-data audit

Everything crible's core (and its hosted GitHub Pages screener) consumes is
**public, keyless open data**. This page is the audit trail: every source,
what it provides, how it is accessed, and under which terms. The zero-key
contract is CI-enforced (the test suite runs with an empty environment,
NFR-009).

## Sources in the keyless core

| Source | Data | Access | License / terms | Role |
|---|---|---|---|---|
| [FinanceDatabase](https://github.com/JerBouma/FinanceDatabase) | The screening universe: ~150k equities (151,170 at the July 2026 refresh), 117 countries — symbol, name, sector, industry, exchange, currency | Python package (bundled open dataset) | MIT-licensed repository | `crible ingest --bootstrap` / nightly universe refresh (`src/crible/universe.py`) |
| Yahoo Finance via [yfinance](https://github.com/ranaroussi/yfinance) | Fundamentals (income/balance/cashflow, annual + quarterly) and daily prices | Public web endpoints, scraped — **no contractual API** | Public but unofficial; aggressively rate-limited. Hence the polite token-bucket budget (330 req/h default), jittered backoff and rolling crawl (ADR-0004). **Not redistributable** (Yahoo ToS: personal use; exchange-licensed data) — see the caveat below the table | Primary statements + prices provider (`src/crible/providers/yfinance_provider.py`) |
| [SEC EDGAR](https://www.sec.gov/search-filings/edgar-application-programming-interfaces) companyfacts | **Audited** US fundamentals — every XBRL fact from 10-K/20-F/40-F filings and their amendments (10-K/A…; the latest filed figure wins) | Keyless JSON API (`data.sec.gov`), fair-access: declared User-Agent (`CRIBLE_SEC_USER_AGENT`) + own 5 req/s budget | **US-government work: public domain**, free to access and reuse | Audited US layer — outranks scraped values at reconciliation (`src/crible/providers/edgar.py`, FR-016, ADR-0005). Filers name their debt in many ways: the total is put together from the long-term part, its current portion and the short-term borrowings, a total that includes the parts going before their sum, or left empty when one part is larger than it or when the loans are told in two ways that differ (a scraped total then stands); it holds no operating lease, which the Yahoo figure of a foreign line does. `CostOfGoodsAndServicesSold` makes a gross profit only where the filing shows that it covers all the revenue |
| [filings.xbrl.org](https://filings.xbrl.org) | **Audited** EU **and UK-listed** fundamentals from official ESEF xBRL-JSON filings (the index also serves 2,885 GB filings — verified 2026-07-16; the sweep walks it unfiltered and a regression test forbids an EU-only filter) | Keyless public JSON:API | Official public filings repository (XBRL International), "no restrictions" | Audited EU+GB layer — outranks scraped values at reconciliation (`src/crible/providers/esef.py`, FR-010), once a wrong sign or a figure in thousands is put right on the evidence of the filing itself or of the same figure in the crawl (`src/crible/compute/filing_errors.py`) |
| [GLEIF](https://www.gleif.org) ISIN→LEI mapping | Daily relationship file linking ISINs to LEIs | Keyless public download (refreshed upstream daily; fetched per run, never committed) | GLEIF publishes it as open data (CC0) | Resolves EU listings to their ESEF filer (`src/crible/providers/gleif.py`) |

The hosted screener is built exclusively from this table: the nightly
`refresh-data` workflow (and `scripts/seed-data.sh`) run the same keyless
pipeline and publish Parquet + JSON artifacts as assets on the rolling
[`data-latest` release](https://github.com/maxgfr/crible/releases/tag/data-latest)
(ADR-0006, ADR-0007) — the only distribution channel: `crible bootstrap`
restores `crible-data.tar.gz`, the Pages deploy attaches `site-data.tar.gz`,
and no data ever travels in git (main stays code-only). Past 2.0 GB (GitHub
refuses an asset of 2 GiB), parts of 1 GB at most and their index
`crible-data.tar.gz.parts.json` take the place of `crible-data.tar.gz`: the
publish cuts it, every reader checks and joins them
(`src/crible/archive_parts.py`). The site's Providers
view is exported with an empty environment, so it always reports the honest
keyless state.

**The yfinance redistribution caveat, stated plainly.** Yahoo's data is
exchange-licensed and its terms allow personal use only — it is *free to
access*, not *open data*. The published dataset carries the crawled daily
OHLCV **series** for the sampled symbols (ADR-0007, decision 2026-07-13) — an
explicitly assumed, documented redistribution risk. The scraped fundamentals
sample stays deliberately small (~100 companies); everything else in the
dataset (SEC EDGAR, ESEF, GLEIF, FinanceDatabase) is cleanly redistributable.
A fully-redistributable dataset would drop Yahoo — and with it the price
series and all price-based ratios, because **no open OHLCV price source
exists**: exchanges monetize market data, and Yahoo/Google merely sublicense
it.

**Site footprint.** The site ships the full universe parquet (~4 MB — a
one-time, browser-cached fetch that powers search over all 151k listings).
Since the EDGAR bulk sweep (2026-07-13), the snapshot covers the whole US
market (audited fundamentals, 8 fiscal years max) plus the crawled European
sample: about 160 MB of parquet, which no browser downloads. The page reads
three files laid out for it, by HTTP range requests: `latest-<id>.parquet` (one
row per company, a column is fetched when a screen names it),
`history-<id>-<n>.parquet` (whole companies, ~500 rows a shard: a company page
fetches one) and `universe-<id>.parquet` (search). `<id>` comes from the
content, so an open page never mixes two datasets; `manifest.json` names them
under `browser`. `snapshot.parquet` and `universe.parquet` stay published, with
the same rows, for downloads and for pages opened before the change. The site also
ships the daily price series as symbol-sorted, size-bounded shards
(`site-data/prices-<n>-<id>.parquet`, named in `manifest.json`, `<id>` from the
content too; ~400-day window; each shard is kept under the
95 MB git wall and the total is watched via the manifest `prices.bytes`). What
Pages serves is only `site-data/`; the rest of the raw layer lives on the
branch/release for bootstrap purposes.

## Bulk-first, local-first additions (2026-07-14)

The 2026-07-14 cycle pushed the design toward **owning the data**: fewer fragile
live per-symbol calls, more keyless bulk downloads crible mirrors locally, and a
**last-good guarantee** on every source. Yahoo shrinks toward a resilient
fallback; the audited, redistributable bulk grows toward the primary layer.

### The local-first data plane (`src/crible/ingest/mirror.py`)

Every bulk archive is fetched **once** into `data/mirror/<source>/`, kept as the
last-good copy, and re-fetched only when stale (ETag/`If-None-Match`, so an
unchanged re-fetch is nearly free). In steady state the ingestion reads the
local mirror, not a live API; on a network failure, or an answer without the
data expected (an error message under HTTP 200), it serves the last-good copy
so **coverage never regresses**, and a whole `crible refresh` can run offline
from the mirror. This is the "self-hosted at the call level" contract.

Two small mirrors are published with the dataset: the ECB rates and the filers'
statement currencies (`mirror/fx/rates.json`, `mirror/defeatbeta/company_tickers.json`).
Every run asks their source again, and has the last-good copy when it is down.
Every job that publishes asks for them, and a publish without them, or without
the amounts in euros the live release has, is refused
(`scripts/publish-data-release.sh`).

**A source that comes back with a fraction is a source that is down.** The copy
held stays, and the next run asks again, when the universe has under 80% of the
listings held, the ticker directory under 8,000 currencies, the split table lost
more than 2% of the splits held, or a FSDS quarter is not whole.

**A listing that changes company** keeps its files until the source has answered
for the new one, then loses those of every source but what the crawl of the same
run brought. In between, its audited files are left out of the compute: they are
the former company's, and the crawl may be the next one's. When more than 1% of a
source's listings (and more than 20) change at once, those stay as they were,
without what the run crawled of them, the others go on, and the heartbeat says
`left_out`. To accept them:
`CRIBLE_ACCEPT_REASSIGNED=1`, or the `accept_reassigned` input of the
refresh-data workflow.

**What the SEC parser of a former version read** carries no revision, or an older
one (`PARSER_REVISION` in `src/crible/providers/edgar.py`, to raise with every
change of what a tag is read as). The next run reads those listings again: from
the bulk archive it takes every night, and from five quarters of FSDS that once,
about two minutes more. Until then the compute leaves out the figures that the
parser of today would not give.

### New audited sources

| Source | Data | Access | License / terms | Tier |
|---|---|---|---|---|
| SEC **Financial Statement Data Sets** (FSDS) | Deep 'as-filed' US history (pre-8-year), quarterly `sub.txt`/`num.txt` | Keyless bulk ZIP per quarter, mirrored (`--fsds-quarters N`) | **US-government work: public domain** | **fully-free** |
| **GLEIF ISIN→LEI** auto-fetch | The relationship file that unlocks the audited-EU (ESEF) layer | `crible ingest --fetch-gleif` streams it to the mirror; `crible refresh` self-heals it | Open data (CC0) | **fully-free** |
| **ECB reference rates** via [Frankfurter](https://frankfurter.dev) | Daily FX rates → `*_eur` companion columns for cross-currency size screens | Keyless JSON, mirrored (`--fetch-fx`) | Open source, redistributable | **fully-free** |
| **Companies House** (UK) Accounts Data Product | Audited UK accounts (iXBRL) — the **non-listed / non-IFRS backfill** (listed consolidated IFRS comes from filings.xbrl.org's GB slice, which outranks it at merge) | Keyless ZIP, mirrored; resolution via operator-provided `data/uk-company-numbers.csv` | **No explicit reuse licence** | **assumed-risk** |
| [CVM open data](https://dados.cvm.gov.br/dataset/cia_aberta-doc-dfp) (Brazil) | **Audited** BR fundamentals — DFP annual statements 2010→, fixed charts of accounts (`CD_CONTA` + `DS_CONTA`: banks and insurers have their own), consolidated preferred, audit opinion included | Keyless yearly ZIPs at stable URLs, mirrored; `.SA` tickers resolved via the FCA `Codigo_Negociacao` register (`src/crible/providers/cvm.py`) | **ODbL** — attribution + share-alike: *Contém dados públicos da CVM* | **fully-free** |
| [TWSE OpenAPI](https://openapi.twse.com.tw) (Taiwan) | **Audited** TW fundamentals — whole-market quarterly statements (~1k listed cos), snapshot-only: history ACCUMULATES forward in the raw layer from adoption (no back-history; income is cumulative YTD → Q4-only annual, Q1-Q3 balances quarterly). TWD has no ECB rate → `*_eur` NULL. TPEx (`.TWO`) = follow-up | Keyless JSON, mirrored daily (`src/crible/providers/twse.py`) | Taiwan OGDL v1 (CC-BY-4.0-compatible); the TWSE ToS explicitly carves these open-data feeds out of its anti-scraping clause. Attribution: *data from TWSE OpenAPI, Taiwan Stock Exchange* | **fully-free** |

`data/issuers.parquet`, published with the raw layer, says for every audited
listing which issuer (LEI, CIK, CNPJ, company number) its raw files are of, and
when its source was last asked. A ticker that changes hands starts again from
nothing: the file dates the change (`since`), and no reader takes anything of before
that day (`src/crible/tenure.py`), whoever it came from: raw files, imported quotes and
bars, splits, cap census. The files themselves go once the source has answered for the
next company; until then the ticker may still go back to the former one. An unchanged filing keeps its raw file, and is asked for again after 90
days, not every night. An archive published before the file existed is read as it
was: its files are those of today's issuer, as fresh as their stamp, but their
history is only merged with a new report when the two have figures in common.

All audited sources write through the same helpers (`src/crible/providers/audited.py`)
and keep only full-year figures with deterministic concept
precedence. `merge_audited` lets companyfacts win recent US periods while FSDS
backfills the deep history. `merge_filings` merges the filings of one source
(FSDS, Companies House) per figure, the newest first: an amendment replaces the
figures it corrects, and the original report keeps the others.

### Two dataset tiers (redistribution, stated plainly)

- **Fully-free** — SEC EDGAR companyfacts + **FSDS**, ESEF, GLEIF, FinanceDatabase,
  ECB/Frankfurter FX. Public-domain or openly-licensed; republishable without
  permission ("free to access and reuse").
- **Assumed-risk** — Yahoo prices, the Stooq/HuggingFace/defeatbeta dumps, the
  **TradingView scanner snapshots**, and **Companies House** (no licence
  stated). Carried as a documented, deliberate redistribution risk, isolated
  from the fully-free tier.
**Keyless is the whole contract, not just the core (decision 2026-07-17).**
crible carries **no keyed source at all**: every data stage — crawl,
enrichment, prices, census — runs with an empty environment, which is also
the CI test contract (NFR-009). The two keyed integrations that briefly
existed (EDINET, OpenDART) were removed the day after they shipped — see
*Rejected / iceboxed* below.

### Rejected / iceboxed this cycle

- **EDINET (Japan) & OpenDART (South Korea)** — REMOVED 2026-07-17 (had
  shipped 2026-07-16 as free-key opt-ins): both need a registered API key,
  and the operator decision is that crible stays **100% keyless** — no
  secret may ever gate a data stage. Licences were fine (PDL1.0 with
  attribution / Korea Public Data Act); access model was the blocker. The
  OpenDART keyless bulk endpoint serves an error page to non-browser
  clients (probed 2026-07-16), so no keyless path exists for KR either.
  JP/KR fundamentals now come only from the scraped tier (Yahoo crawl).
  If a keyless bulk source appears for either market, it can re-enter via
  the standard cycle pattern (`src/crible/ingest/enrich/br.py` is the
  template).
- **Deutsche Börse Public Dataset (AWS)** — REJECTED: non-commercial licence and
  the dataset is marked deprecated.
- **NSE/BSE bhavcopy (India)** — ICEBOX: freely downloadable but redistribution
  ToS not established.

## Google Finance — evaluated and rejected (2026-07-13)

Asked for explicitly, investigated, and rejected:

- Google's official Finance API was deprecated on 2011-05-26 and **shut down
  permanently on 2012-10-20**. There has been no official API since.
- The only surviving official surface is the `GOOGLEFINANCE()` function inside
  Google Sheets — an internal mechanism (not an API), delayed 15–20 minutes,
  unusable for headless ingestion.
- Everything marketed as a "Google Finance API" in 2026 is a **third-party
  paid scraper** (Apify and similar), and scraping google.com/finance directly
  is both bot-protected and against Google's Terms of Service.

Any of those paths would break at least one core contract (zero-key,
zero-cost, public data, ToS-respecting). The role Google Finance would have
filled is already covered by yfinance + ESEF.

## Imported price dumps — published series (2026-07-13)

No open-licensed OHLCV source exists (exchanges monetize market data), but
free full-history DUMPS do. Under ADR-0007 (decision 2026-07-13), crible now
publishes the price **series** from these dumps too, an explicitly assumed
redistribution risk — neither dump carries an open license. `crible
import-prices` writes two artifacts per source: the windowed OHLCV series
(last ~400 days) into `data/prices/<source>.parquet` (Stooq: one
`stooq-<market>.parquet` per market, so the weekly market rotation
accumulates instead of overwriting), exported to the site as
`site-data/prices-*.parquet`; and the per-symbol distillate (last close,
as-of date, trailing 6-month return) into `data/prices-latest.parquet`, which
the snapshot still consumes as a valuation/momentum fallback when the crawl
has no bars (staleness stays visible via `price_asof`). Two sources closing on
the same date settle by source priority (the dumps before a TradingView
snapshot).

The company drawer's **live quote** chip is display-only (never a score, a
rank or the invest signal). On the hosted static site it asks Yahoo's public
chart endpoint directly from the browser, then the corsproxy.io / allorigins
mirrors, which see every ticker looked up. A self-hosted API build sends the
ticker nowhere by default — no chip, no third-party request; its operator opts
in at build time with `VITE_LIVE_QUOTE=1` (the direct Yahoo call) or
`VITE_LIVE_QUOTE_PROXY=1` (direct, then the mirrors). The chip names the route
the quote took.

| Dump | Coverage | Access | Freshness | Terms |
|---|---|---|---|---|
| [paperswithbacktest/Stocks-Daily-Price](https://huggingface.co/datasets/paperswithbacktest/Stocks-Daily-Price) | ~7k US listings, daily, full history | 4 parquet shards, plain HTTPS, **no key/API** — pulled weekly by the nightly | Refreshed ~monthly (2026-07-09 at audit time). **Paid since October 2026** (downloads gated behind a Papers With Backtest subscription): no longer pulled by the workflows; defeatbeta covers the same US listings. `crible import-prices huggingface` still works with access | License "other" (unspecified) — series published as an assumed risk |
| [Stooq bulk archives](https://stooq.com/db/h/) | Worldwide (US, DE, UK, JP, PL…), daily, decades | **`crible stooq-download <dataset> --import`** clears the two anti-bot layers headlessly (SHA-256 proof-of-work + a 4-char image captcha, OCR'd by the optional `captcha` extra; verified 2026-07-13) — or manual download then `crible import-prices <zip>` | Daily | No published license — series published as an assumed risk. Stooq bars are pre-adjusted, so `adj_close` stays NULL |
| [defeatbeta/yahoo-finance-data](https://huggingface.co/datasets/defeatbeta/yahoo-finance-data) | ~12k US listings (incl. OTC/ETF), daily, full history + dividends/splits/shares outstanding + statements | One parquet per table, plain HTTPS, **no key/API** — `crible import-prices defeatbeta` (weekly in the nightly + Monday workflow) | Refreshed ~weekly (update time in the dataset's `spec.json`; prices to 2026-07-15 at audit time, evaluated 2026-07-16) | Labeled ODC-BY, but the data is **Yahoo-derived, re-scraped by a single maintainer** — that label cannot cleanse Yahoo's exchange-licensed terms, so it lands in the assumed-risk tier like Stooq. Split-adjusted bars only → `adj_close` stays NULL |

The `import-prices` workflow (manual dispatch) forces a HuggingFace refresh +
snapshot recompute + republish anytime; the nightly refresh pulls it weekly
on its own.

### TradingView scanner — whole-market snapshot, assumed-risk (2026-07-16)

`POST scanner.tradingview.com/{country}/scan` — keyless, one request returns a
country's ENTIRE stock list with close, currency and a **numeric market cap**
(verified 2026-07-16: France 598 stocks, Germany 32,944 rows incl. worldwide
cross-listings; ~40 country slugs probed live, ~100k listings total).
`crible import-prices tradingview` runs it daily in the nightly:

- **Terms, stated plainly: TradingView's ToS forbids scraping.** This is an
  explicitly assumed, documented redistribution risk — the same tier as the
  Yahoo crawl and the Stooq/defeatbeta dumps.
- **Snapshot-only limitation**: no history. Never a series source, never a
  momentum source — the column-aware distillate merge records momentum
  provenance so a TradingView close can refresh a quote but never erase a
  dump's `return_6m`. It does not feed the crawl deferral either: the
  yfinance crawl stays the only bar source for EU/world charts.
- **Role**: daily close freshness for listings no dump covers (continental
  Europe, Asia, the long tail) + the **cap census**
  (`data/caps/tradingview.parquet`, published) that ranks the top-10k global
  companies — unmatched listings are kept with `symbol=NULL` so the census
  can reveal what the universe lacks. A cap comes in the currency the company is
  sized in (`cap_currency`), which is not the one of the close in Santiago, Buenos
  Aires (pesos over dollars) or London (pounds over pence); the ECB rates neither
  peso, so those caps stay empty. A close in another currency than its listing's
  is not kept as a quote, and takes away the one an earlier scan stored. The scan
  of the US also takes the depositary receipts
  (`type` = `dr`): their cap over their close is the company counted in receipts,
  the only trace of a receipt's ratio in the data (see INDICATORS.md), and the
  same count tells a share count in thousands or from before a split. Its `subtype` (common / preferred) is
  what tells a preferred share whose symbol says nothing (`METAM`, `LANDP`):
  such a line gets no price-based figure when it is listed on a US exchange or
  issued by a US or Canadian company. Elsewhere « preferred » is equity
  without a vote and keeps its multiples (`VOW3.DE`, `PETR4.SA`).
- Degradable enrichment: per-country failures are counted and skipped
  (heartbeat `imports.tradingview.countries_failed`), never fatal; last-good
  = the data-latest restore cycle.

### defeatbeta — additional + fallback, never audited-tier (2026-07-16)

The [defeat-beta/defeatbeta-api](https://github.com/defeat-beta/defeatbeta-api)
project's HF dataset was evaluated as a data source and adopted with a strictly
bounded role — **additional + fallback**:

- **Prices + capital events (the real value)** — fills the documented "audited
  US fundamentals but no prices" gap in bulk, without rate limits. Dividends,
  splits and shares outstanding land in `data/events/defeatbeta-*.parquet`
  (published, full history). Every symbol it prices drops out of the Yahoo
  top-up AND defers its marathon slot (`defer_covered_symbols`, 30 days at
  most, re-applied nightly while the dump's last bar is under 45 days old), so
  the crawl budget flows to Europe and the world, which defeatbeta does not
  cover.
- **Fundamentals (last resort only)** — `crible import-fundamentals defeatbeta`
  fills ONLY symbols with no audited raw and no crawled yfinance statements
  (`fundamentals_gap_symbols`). The snapshot tags them `provider=defeatbeta`;
  audited values still reconcile on top (the reconcile seam is source-agnostic).
- **Bus factor, stated plainly** — a single maintainer re-scraping Yahoo
  ("I will update the data regularly"): treated as a degradable enrichment.
  No mirror; the last-good guarantee is the data-latest restore→publish cycle,
  and the crawl takes the symbols back once their last bar is 45 days old.
- **Not a dependency** — the tables are read directly over DuckDB httpfs
  (`src/crible/ingest/defeatbeta.py`); the `defeatbeta-api` Python package is
  not installed. Zero-key contract unchanged.

## Removed sources (open-data cleanup, 2026-07-13)

- **Stooq** — the specced *live per-symbol CSV* fallback never became
  load-bearing: those endpoints sit behind a JS proof-of-work wall (verified
  2026-07-07) and no redistribution license is published, so the dead live-CSV
  code paths were removed. The bulk archives stay a supported DUMP source: as of
  2026-07-13 `crible stooq-download` clears that same proof-of-work plus the
  download image captcha headlessly (the captcha is OCR'd by the optional
  `captcha` extra), and its series are published under the ADR-0007 policy.
- **SimFin / FMP / EODHD keyed plugins** — deleted. SimFin's free license is
  personal-research only and even paid tiers bar redistribution; the others
  are commercial services. Keeping crible fully open data means the shipped
  catalog is keyless-only. The provider *seam* remains
  (`src/crible/providers/base.py`): third-party keyed plugins stay possible,
  off by default, never part of the core or the hosted dataset.
