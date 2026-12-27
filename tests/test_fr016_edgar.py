"""FR-016 — EDGAR enrichment: ticker→CIK resolution, companyfacts parsing
(FY annual frames + discrete-quarter frames, latest-filed wins, capex sign,
YTD dropped), SEC fair-access User-Agent, period alignment with dated
scraped periods, audited provenance.
"""

from __future__ import annotations

import pandas as pd
import pytest

from crible.compute.reconcile import align_periods, reconcile
from crible.compute.snapshot import build_snapshot, build_symbol_snapshot
from crible.ingest.raw import write_raw_statement
from crible.providers.edgar import EdgarClient, facts_to_frames, resolve_ciks

from tests.test_fr003_compute import income_frame
from tests.test_fsds import _us_universe


def _fact(start, end, val, *, form="10-K", fp="FY", filed="2024-11-01"):
    entry = {"end": end, "val": val, "form": form, "fp": fp, "filed": filed}
    if start is not None:
        entry["start"] = start
    return entry


COMPANYFACTS = {
    "cik": 320193,
    "entityName": "APPLE INC",
    "facts": {
        "us-gaap": {
            "RevenueFromContractWithCustomerExcludingAssessedTax": {
                "units": {
                    "USD": [
                        _fact("2023-10-01", "2024-09-28", 391_035_000_000.0),
                        # an earlier filing of the same period loses to latest-filed
                        _fact("2023-10-01", "2024-09-28", 390_000_000_000.0, filed="2024-10-15"),
                        # a DISCRETE Q4 duration re-reported inside the 10-K → quarterly frame
                        _fact("2024-06-30", "2024-09-28", 94_930_000_000.0),
                        # a discrete 10-Q quarter → quarterly frame (not annual)
                        _fact("2023-10-01", "2023-12-30", 119_575_000_000.0, form="10-Q", fp="Q1"),
                    ]
                },
            },
            "NetIncomeLoss": {"units": {"USD": [_fact("2023-10-01", "2024-09-28", 93_736_000_000.0)]}},
            "Assets": {"units": {"USD": [_fact(None, "2024-09-28", 364_980_000_000.0)]}},
            "NetCashProvidedByUsedInOperatingActivities": {
                "units": {"USD": [_fact("2023-10-01", "2024-09-28", 118_254_000_000.0)]}
            },
            "PaymentsToAcquirePropertyPlantAndEquipment": {
                "units": {"USD": [_fact("2023-10-01", "2024-09-28", 9_447_000_000.0)]}
            },
            "WeightedAverageNumberOfSharesOutstandingBasic": {
                "units": {"shares": [_fact("2023-10-01", "2024-09-28", 15_343_783_000.0)]}
            },
            "ShortTermInvestments": {"units": {"USD": [_fact(None, "2024-09-28", 35_228_000_000.0)]}},
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest": {
                "units": {"USD": [_fact("2023-10-01", "2024-09-28", 123_485_000_000.0)]}
            },
        }
    },
}


# ------------------------------------------------------------------ directory


def test_fr016_ticker_cik_resolution_matches_and_counts_unmatched() -> None:
    tickers = {"AAPL": 320193, "BRK-B": 1067983}
    companies = [{"symbol": "AAPL"}, {"symbol": "BRK-B"}, {"symbol": "ZZZZ"}]
    resolved, unmatched = resolve_ciks(companies, tickers)
    assert resolved == {"AAPL": 320193, "BRK-B": 1067983}
    # FR-016: unmatched are COUNTED, never errored (the ESEF AC-4 pattern)
    assert unmatched == ["ZZZZ"]


# --------------------------------------------------------------- companyfacts


def test_fr016_companyfacts_map_to_canonical_annual_frames() -> None:
    frames = facts_to_frames(COMPANYFACTS)
    income = frames[("income", "annual")].set_index("period")
    balance = frames[("balance", "annual")].set_index("period")
    cashflow = frames[("cashflow", "annual")].set_index("period")
    # latest-filed wins; the discrete quarters stay OUT of the annual frame
    assert list(income.index) == ["2024-09-28"]
    assert income.loc["2024-09-28", "TotalRevenue"] == 391_035_000_000.0
    assert income.loc["2024-09-28", "NetIncome"] == 93_736_000_000.0
    assert income.loc["2024-09-28", "BasicAverageShares"] == 15_343_783_000.0
    assert balance.loc["2024-09-28", "TotalAssets"] == 364_980_000_000.0
    # short-term investments land under the yfinance vocabulary column
    assert balance.loc["2024-09-28", "OtherShortTermInvestments"] == 35_228_000_000.0
    # pretax income unlocks the canonical EBIT derivation for audited-only US
    assert income.loc["2024-09-28", "PretaxIncome"] == 123_485_000_000.0
    # capex sign flips to the yfinance convention (negative outflow → FCF = ocf + capex)
    assert cashflow.loc["2024-09-28", "CapitalExpenditure"] == -9_447_000_000.0
    assert cashflow.loc["2024-09-28", "OperatingCashFlow"] == 118_254_000_000.0


def test_fr016_companyfacts_emit_discrete_quarterly_frames() -> None:
    """TTM v2: discrete 70-100-day durations (10-Qs + the Q4 re-reported
    inside the 10-K) land in (statement, 'quarterly'); YTD spans are dropped,
    never differenced."""
    facts = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            _fact("2023-10-01", "2023-12-30", 100.0, form="10-Q", fp="Q1"),
                            _fact("2023-12-31", "2024-03-30", 110.0, form="10-Q", fp="Q2"),
                            _fact("2024-03-31", "2024-06-29", 120.0, form="10-Q", fp="Q3"),
                            # Q4 discrete duration re-reported inside the 10-K
                            _fact("2024-06-30", "2024-09-28", 130.0),
                            # a 6-month YTD duration MUST be dropped, never differenced
                            _fact("2023-10-01", "2024-03-30", 210.0, form="10-Q", fp="Q2"),
                        ]
                    }
                },
                "NetCashProvidedByUsedInOperatingActivities": {
                    "units": {
                        "USD": [
                            _fact("2023-10-01", "2023-12-30", 20.0, form="10-Q", fp="Q1"),
                            _fact("2023-12-31", "2024-03-30", 21.0, form="10-Q", fp="Q2"),
                        ]
                    }
                },
                "PaymentsToAcquirePropertyPlantAndEquipment": {
                    "units": {"USD": [_fact("2023-10-01", "2023-12-30", 5.0, form="10-Q", fp="Q1")]}
                },
            }
        }
    }
    frames = facts_to_frames(facts)
    income = frames[("income", "quarterly")].set_index("period")
    assert list(income.index) == ["2023-12-30", "2024-03-30", "2024-06-29", "2024-09-28"]
    assert income["TotalRevenue"].tolist() == [100.0, 110.0, 120.0, 130.0]  # YTD absent
    cashflow = frames[("cashflow", "quarterly")].set_index("period")
    assert cashflow.loc["2023-12-30", "OperatingCashFlow"] == 20.0
    # capex sign flips in the quarterly frame too
    assert cashflow.loc["2023-12-30", "CapitalExpenditure"] == -5.0
    # balance stays annual-only (point-in-time — the TTM excludes it)
    assert ("balance", "quarterly") not in frames


def test_fr016_first_listed_concept_keeps_the_column() -> None:
    facts = {
        "facts": {
            "us-gaap": {
                "Revenues": {"units": {"USD": [_fact("2024-01-01", "2024-12-31", 100.0)]}},
                "SalesRevenueNet": {"units": {"USD": [_fact("2024-01-01", "2024-12-31", 999.0)]}},
            }
        }
    }
    income = facts_to_frames(facts)[("income", "annual")].set_index("period")
    assert income.loc["2024-12-31", "TotalRevenue"] == 100.0


# -------------------------------------------------------------- service cycle


def _seed_universe(tmp_path, monkeypatch) -> None:
    import duckdb as _duckdb

    from crible.universe import bootstrap_universe
    from tests.test_fr001_universe import fixture_frame

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    con = _duckdb.connect(str(tmp_path / "crible.duckdb"))
    bootstrap_universe(con, fixture_frame())
    con.close()


def test_fr016_service_cycle_writes_edgar_raw_and_counts_unmatched(tmp_path, monkeypatch) -> None:
    from crible.ingest.service import run_edgar_cycle

    _seed_universe(tmp_path, monkeypatch)

    class FakeClient:
        def company_tickers(self):
            raise AssertionError("ticker_map injected — the directory is not re-fetched")

        def companyfacts(self, cik):
            assert cik == 320193
            return COMPANYFACTS

    outcome = run_edgar_cycle(limit=10, client=FakeClient(), ticker_map={"AAPL": 320193})
    assert outcome["enriched"] == ["AAPL"]
    assert outcome["unmatched"] == 0  # AAPL is the fixture's only US listing
    files = list(tmp_path.glob("raw/provider=edgar/symbol=AAPL/*.parquet"))
    assert len(files) == 4  # income + balance + cashflow + quarterly income
    # the fixture's two discrete-quarter revenue facts (the Q1 10-Q and the
    # Q4-inside-10-K) now feed a quarterly income frame instead of being dropped


def test_fr016_two_share_classes_of_one_issuer_fetch_its_facts_once(tmp_path, monkeypatch) -> None:
    """GOOG and GOOGL share a CIK: one companyfacts document serves both
    listings — it used to be requested once per symbol."""
    import duckdb as _duckdb
    import pandas as pd

    from crible.ingest.service import run_edgar_cycle
    from crible.universe import bootstrap_universe
    from tests.test_fr001_universe import fixture_frame

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    frame = fixture_frame()
    apple = frame[frame["symbol"] == "AAPL"]
    classes = pd.concat([apple.assign(symbol="GOOG"), apple.assign(symbol="GOOGL")])
    con = _duckdb.connect(str(tmp_path / "crible.duckdb"))
    bootstrap_universe(con, pd.concat([frame, classes], ignore_index=True))
    con.close()

    calls: list[int] = []

    class CountingClient:
        def companyfacts(self, cik):
            calls.append(cik)
            return COMPANYFACTS

    outcome = run_edgar_cycle(
        limit=10, client=CountingClient(), ticker_map={"AAPL": 320193, "GOOG": 1652044, "GOOGL": 1652044}
    )
    assert sorted(outcome["enriched"]) == ["AAPL", "GOOG", "GOOGL"]
    assert sorted(calls) == [320193, 1652044]  # one document per issuer
    for symbol in ("GOOG", "GOOGL"):
        assert len(list(tmp_path.glob(f"raw/provider=edgar/symbol={symbol}/*.parquet"))) == 4


def test_fr016_service_cycle_outage_records_and_resumes(tmp_path, monkeypatch) -> None:
    from crible.ingest.service import run_edgar_cycle

    _seed_universe(tmp_path, monkeypatch)

    class DownClient:
        def companyfacts(self, cik):
            raise ConnectionError("data.sec.gov unreachable")

    outcome = run_edgar_cycle(limit=10, client=DownClient(), ticker_map={"AAPL": 320193})
    assert outcome["outage"] is not None
    assert list(tmp_path.glob("raw/provider=edgar/**/*.parquet")) == []  # no partial writes


def test_fr016_directory_outage_is_recorded_not_raised(tmp_path, monkeypatch) -> None:
    from crible.ingest.service import run_edgar_cycle

    _seed_universe(tmp_path, monkeypatch)

    class DownDirectory:
        def company_tickers(self):
            raise ConnectionError("www.sec.gov unreachable")

    outcome = run_edgar_cycle(limit=10, client=DownDirectory())
    assert outcome["outage"] is not None and "company_tickers" in outcome["outage"]


# ----------------------------------------------------------------------- bulk


def _bulk_zip(tmp_path, members: dict[str, dict]):
    import json
    import zipfile

    path = tmp_path / "companyfacts.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("README.txt", "not a filing")  # ignored
        for name, payload in members.items():
            archive.writestr(name, json.dumps(payload))
    return path


def test_fr016_bulk_ingests_every_resolved_us_issuer(tmp_path, monkeypatch) -> None:
    """ADR-0005 scale-up: one archive → the audited layer for every resolved
    US listing; unresolved CIKs are skipped; the task is marked fetched so
    the per-CIK cycle finds nothing due afterwards."""
    import duckdb as _duckdb

    from crible.ingest.service import run_edgar_bulk, run_edgar_cycle

    _seed_universe(tmp_path, monkeypatch)
    zip_path = _bulk_zip(
        tmp_path,
        {
            "CIK0000320193.json": COMPANYFACTS,
            "CIK0000000001.json": COMPANYFACTS,  # not in the ticker map — skipped
        },
    )
    outcome = run_edgar_bulk(zip_path=zip_path, ticker_map={"AAPL": 320193}, download=False)
    assert outcome["enriched"] == 1
    assert outcome["outage"] is None
    files = list(tmp_path.glob("raw/provider=edgar/symbol=AAPL/*.parquet"))
    assert len(files) == 4  # income + balance + cashflow + quarterly income
    # the fixture's two discrete-quarter revenue facts (the Q1 10-Q and the
    # Q4-inside-10-K) now feed a quarterly income frame instead of being dropped

    con = _duckdb.connect(str(tmp_path / "crible.duckdb"))
    fetched = con.execute("SELECT last_fetched_at FROM edgar_tasks WHERE symbol = 'AAPL'").fetchone()[0]
    con.close()
    assert fetched is not None

    class NeverCalled:
        def companyfacts(self, cik):
            raise AssertionError("bulk marked AAPL fetched — nothing is due")

    followup = run_edgar_cycle(limit=10, client=NeverCalled(), ticker_map={"AAPL": 320193})
    assert followup["enriched"] == []

    # nightly re-run over the SAME archive: identical data is never
    # re-stamped, so unchanged issuers stay clean for incremental compute
    rerun = run_edgar_bulk(zip_path=zip_path, ticker_map={"AAPL": 320193}, download=False)
    assert rerun["enriched"] == 1  # processed, but…
    assert len(list(tmp_path.glob("raw/provider=edgar/symbol=AAPL/*.parquet"))) == 4  # …no new files


def test_fr016_cycle_freshness_survives_a_fresh_operational_db(tmp_path, monkeypatch) -> None:
    """Same CI amnesia fix as ESEF: a fresh crible.duckdb re-derives
    edgar_tasks freshness from the restored raw layer."""
    from crible.ingest.service import run_edgar_cycle

    _seed_universe(tmp_path, monkeypatch)

    class OneShotClient:
        def companyfacts(self, cik):
            return COMPANYFACTS

    outcome = run_edgar_cycle(limit=10, client=OneShotClient(), ticker_map={"AAPL": 320193})
    assert outcome["enriched"] == ["AAPL"]

    (tmp_path / "crible.duckdb").unlink()
    _seed_universe(tmp_path, monkeypatch)

    class NeverCalled:
        def companyfacts(self, cik):
            raise AssertionError("freshness was re-seeded from raw — nothing is due")

    followup = run_edgar_cycle(limit=10, client=NeverCalled(), ticker_map={"AAPL": 320193})
    assert followup["enriched"] == []


def test_fr016_bulk_without_archive_and_download_disabled_skips(tmp_path, monkeypatch) -> None:
    from crible.ingest.service import run_edgar_bulk

    _seed_universe(tmp_path, monkeypatch)
    outcome = run_edgar_bulk(zip_path=tmp_path / "missing.zip", ticker_map={"AAPL": 320193}, download=False)
    assert outcome["skipped"] is not None
    assert list(tmp_path.glob("raw/provider=edgar/**/*.parquet")) == []


@pytest.mark.parametrize(("age_days", "downloads"), [(1, 0), (7, 1)])
def test_fr016_bulk_downloads_a_new_archive_every_week(tmp_path, monkeypatch, age_days, downloads) -> None:
    """The archive was downloaded once and never again: a self-hosted loop read
    the same one every week, and stamping each issuer as fetched kept the
    per-CIK cycle away too — no new 10-K ever came in."""
    import os
    import time as _time

    from crible.ingest.service import run_edgar_bulk

    _seed_universe(tmp_path, monkeypatch)
    fresh = _bulk_zip(tmp_path, {"CIK0000320193.json": COMPANYFACTS}).read_bytes()
    archive = _bulk_zip(tmp_path, {})  # what the first run kept
    then = _time.time() - age_days * 86400
    os.utime(archive, (then, then))
    calls = []

    class Client:
        def download_bulk(self, dest):
            calls.append(dest)
            dest.write_bytes(fresh)

    outcome = run_edgar_bulk(client=Client(), ticker_map={"AAPL": 320193})
    assert len(calls) == downloads
    assert outcome["enriched"] == downloads


def test_fr016_bulk_never_ages_an_archive_the_caller_gave(tmp_path, monkeypatch) -> None:
    import os

    from crible.ingest.service import run_edgar_bulk

    _seed_universe(tmp_path, monkeypatch)
    archive = _bulk_zip(tmp_path, {"CIK0000320193.json": COMPANYFACTS})
    os.utime(archive, (0, 0))

    class Client:
        def download_bulk(self, dest):
            raise AssertionError("the caller's own archive")

    outcome = run_edgar_bulk(zip_path=archive, client=Client(), ticker_map={"AAPL": 320193})
    assert outcome["enriched"] == 1


def test_fr016_bulk_a_refused_refresh_is_an_outage(tmp_path, monkeypatch) -> None:
    """Never the old archive read again as if it were today's."""
    import os

    import duckdb as _duckdb

    from crible.ingest.service import run_edgar_bulk

    _seed_universe(tmp_path, monkeypatch)
    archive = _bulk_zip(tmp_path, {"CIK0000320193.json": COMPANYFACTS})
    os.utime(archive, (0, 0))

    class Client:
        def download_bulk(self, dest):
            raise _http_error(403)

    outcome = run_edgar_bulk(client=Client(), ticker_map={"AAPL": 320193})
    assert "companyfacts.zip" in outcome["outage"] and outcome["enriched"] == 0
    assert archive.exists()
    con = _duckdb.connect(str(tmp_path / "crible.duckdb"))
    assert con.execute("SELECT count(*) FROM edgar_tasks WHERE last_fetched_at IS NOT NULL").fetchone() == (
        0,
    )
    con.close()


def test_fr016_facts_cap_at_eight_fiscal_years() -> None:
    facts = {
        "facts": {
            "us-gaap": {
                "NetIncomeLoss": {
                    "units": {
                        "USD": [
                            _fact(f"{year}-01-01", f"{year}-12-31", float(year)) for year in range(2010, 2026)
                        ]
                    }
                }
            }
        }
    }
    income = facts_to_frames(facts)[("income", "annual")]
    assert len(income) == 8  # bounded history keeps the snapshot publishable
    assert list(income["period"])[0] == "2018-12-31"
    assert list(income["period"])[-1] == "2025-12-31"


# ---------------------------------------------------------------- fair access


def test_fr016_client_sends_declared_user_agent() -> None:
    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}

    class FakeHttp:
        def __init__(self):
            self.headers_seen: list[dict] = []

        def get(self, url, headers=None, **_):
            self.headers_seen.append(dict(headers or {}))
            return FakeResponse()

    http = FakeHttp()
    client = EdgarClient(http=http, user_agent="crible-test (test@example.com)")
    assert client.company_tickers() == {"AAPL": 320193}
    assert http.headers_seen[0]["User-Agent"] == "crible-test (test@example.com)"


def test_fr016_sec_user_agent_never_contains_a_url() -> None:
    """The SEC Akamai WAF 403s any User-Agent carrying an http(s) URL — the
    silent-EDGAR-outage root cause. The shipped default must be URL-free, and
    an env value with a URL is stripped defensively."""
    from crible import config

    assert "://" not in config.DEFAULT_SEC_USER_AGENT
    assert "://" not in config.sec_user_agent()


def test_fr016_sec_user_agent_strips_a_url_from_the_env(monkeypatch) -> None:
    from crible import config

    monkeypatch.setenv("CRIBLE_SEC_USER_AGENT", "crible (me@example.com; +https://github.com/x/y)")
    ua = config.sec_user_agent()
    assert "://" not in ua and "github.com" not in ua
    assert ua.startswith("crible") and "me@example.com" in ua


# ---------------------------------------------------------- period alignment


def test_fr016_audited_periods_align_to_dated_scraped_periods() -> None:
    """The Finding-A fix: EDGAR's fiscal end ("2024-09-28") must reconcile
    with yfinance's dated period ("2024-09-30") — same fiscal year."""
    scraped = {
        ("income", "annual"): income_frame(
            {"TotalRevenue": [95.0, 100.0], "NetIncome": [9.0, 10.0]},
            ["2023-09-30", "2024-09-30"],
        ),
    }
    audited = {
        ("income", "annual"): income_frame({"TotalRevenue": [120.0]}, ["2024-09-28"]),
    }
    snapshot = build_symbol_snapshot("AAPL", scraped, audited_frames=audited, computed_at=1.0)
    by_period = snapshot.set_index("period")
    assert by_period.loc["2024-09-30", "revenue"] == 120.0  # audited wins, aligned label
    assert "revenue" in by_period.loc["2024-09-30", "audited_fields"]
    assert "2024-09-28" not in by_period.index  # no phantom extra period


def test_fr016_align_periods_leaves_ambiguous_years_untouched() -> None:
    # a bare year (ESEF) says nothing about which of the two it is; a full date
    # would (tests/test_fiscal_years.py)
    audited = pd.DataFrame({"revenue": [1.0]}, index=["2024"])
    scraped_index = pd.Index(["2024-03-31", "2024-09-30"])  # two scraped periods in 2024
    aligned = align_periods(audited, scraped_index)
    assert list(aligned.index) == ["2024"]  # ambiguous — conservative


def test_fr016_align_periods_never_collapses_two_audited_periods_onto_one_label() -> None:
    """Mirror of the guard above: two audited labels inside one fiscal year must
    not BOTH be renamed onto the single scraped label of that year. The
    duplicated index made reconcile's .loc[period, column] a Series and
    "The truth value of a Series is ambiguous" aborted the whole compute stage
    (2026-07-29 nightly, run 30413277070)."""
    audited = pd.DataFrame({"revenue": [1.0, 2.0]}, index=["2024-06-30", "2024-09-30"])
    scraped = pd.DataFrame({"revenue": [3.0]}, index=["2024-12-31"])
    aligned = align_periods(audited, scraped.index)
    assert list(aligned.index) == ["2024-06-30", "2024-09-30"]  # ambiguous — untouched
    assert not aligned.index.has_duplicates
    reconcile(scraped, aligned, symbol="X")  # no ValueError


# ----------------------------------------------------------------- provenance


def test_fr016_snapshot_provenance_for_audited_only_symbols(tmp_path) -> None:
    frame = pd.DataFrame({"period": ["2024-09-28"], "TotalRevenue": [391.0], "NetIncome": [93.0]})
    write_raw_statement(
        tmp_path,
        symbol="AAPL",
        provider="edgar",
        statement_type="income",
        freq="annual",
        frame=frame,
        fetched_at=1_000.0,
    )
    snapshot = build_snapshot(tmp_path, symbols=["AAPL"])
    assert set(snapshot["provider"]) == {"edgar"}  # not mislabeled yfinance


def test_fr016_variant_tags_fill_beneish_and_yield_inputs() -> None:
    facts = {
        "facts": {
            "us-gaap": {
                "SellingGeneralAndAdministrativeExpense": {
                    "units": {"USD": [_fact("2023-01-01", "2023-12-30", 3e9)]}
                },
                "DepreciationDepletionAndAmortization": {
                    "units": {"USD": [_fact("2023-01-01", "2023-12-30", 5e8)]}
                },
                "PropertyPlantAndEquipmentGross": {"units": {"USD": [_fact(None, "2023-12-30", 2e9)]}},
                "LongTermDebtNoncurrent": {"units": {"USD": [_fact(None, "2023-12-30", 1e9)]}},
                # ASC 842 presentations (observed live on HSIC 2026-07-17):
                # PPE and LTD only exist through the finance-lease combined tags
                "PropertyPlantAndEquipmentAndFinanceLeaseRightOfUseAssetAfterAccumulatedDepreciationAndAmortization": {
                    "units": {"USD": [_fact(None, "2023-12-30", 9e8)]}
                },
                "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": {
                    "units": {"USD": [_fact(None, "2023-12-30", 4e8)]}
                },
                "PaymentsToAcquireProductiveAssets": {
                    "units": {"USD": [_fact("2023-01-01", "2023-12-30", 2e8)]}
                },
                "PaymentsOfDividendsCommonStock": {
                    "units": {"USD": [_fact("2023-01-01", "2023-12-30", 1e8)]}
                },
                "ProceedsFromIssuanceOfCommonStock": {
                    "units": {"USD": [_fact("2023-01-01", "2023-12-30", 5e7)]}
                },
            }
        }
    }
    frames = facts_to_frames(facts)
    income = frames[("income", "annual")]
    assert income.loc[0, "SellingGeneralAndAdministration"] == 3e9
    cashflow = frames[("cashflow", "annual")]
    assert cashflow.loc[0, "DepreciationAndAmortization"] == 5e8
    # SEC reports payments as positive outflows; canonical convention negates
    assert cashflow.loc[0, "CapitalExpenditure"] == -2e8
    assert cashflow.loc[0, "CashDividendsPaid"] == -1e8
    assert cashflow.loc[0, "CommonStockIssuance"] == 5e7
    balance = frames[("balance", "annual")]
    assert balance.loc[0, "GrossPPE"] == 2e9
    assert balance.loc[0, "NetPPE"] == 9e8
    assert balance.loc[0, "LongTermDebt"] == 1e9
    assert balance.loc[0, "CashAndCashEquivalents"] == 4e8


def test_fr016_classic_cash_tag_outranks_the_restricted_variant() -> None:
    facts = {
        "facts": {
            "us-gaap": {
                "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [_fact(None, "2023-12-30", 3e8)]}},
                "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": {
                    "units": {"USD": [_fact(None, "2023-12-30", 4e8)]}
                },
            }
        }
    }
    frames = facts_to_frames(facts)
    assert frames[("balance", "annual")].loc[0, "CashAndCashEquivalents"] == 3e8


def test_fr016_lease_combined_debt_tag_is_a_fallback_only() -> None:
    """LongTermDebtAndCapitalLeaseObligations maps to LongTermDebt but the
    narrow noncurrent tag keeps the column when both are filed."""
    facts = {
        "facts": {
            "us-gaap": {
                "LongTermDebtNoncurrent": {"units": {"USD": [_fact(None, "2023-12-30", 1e9)]}},
                "LongTermDebtAndCapitalLeaseObligations": {
                    "units": {"USD": [_fact(None, "2023-12-30", 1.2e9)]}
                },
            }
        }
    }
    frames = facts_to_frames(facts)
    assert frames[("balance", "annual")].loc[0, "LongTermDebt"] == 1e9

    only_combined = {
        "facts": {
            "us-gaap": {
                "LongTermDebtAndCapitalLeaseObligations": {
                    "units": {"USD": [_fact(None, "2023-12-30", 1.2e9)]}
                },
            }
        }
    }
    frames = facts_to_frames(only_combined)
    assert frames[("balance", "annual")].loc[0, "LongTermDebt"] == 1.2e9


def test_fr016_fsds_year_relabels_do_not_duplicate_fiscal_years() -> None:
    """FSDS labels 52/53-week fiscal years -12-31 while companyfacts keeps the
    true end date; the merge must not let the relabeled twin through as a
    phantom extra year (observed live on HSIC: identical values in consecutive
    periods → Beneish ratio components exactly 1.0, revenue_growth 0.0)."""
    from crible.providers.audited import merge_audited

    primary = {
        ("income", "annual"): pd.DataFrame(
            {"period": ["2023-12-30", "2024-12-28"], "TotalRevenue": [12_339e6, 12_673e6]}
        )
    }
    fsds = {
        ("income", "annual"): pd.DataFrame(
            {
                "period": ["2016-12-31", "2023-12-31", "2024-12-31"],
                "TotalRevenue": [11_572e6, 12_339e6, 12_673e6],
            }
        )
    }
    merged = merge_audited(primary, fsds)
    assert sorted(merged[("income", "annual")]["period"].astype(str)) == [
        "2016-12-31",
        "2023-12-30",
        "2024-12-28",
    ]


def test_fr016_quarterly_merge_keeps_same_year_periods() -> None:
    """Several discrete quarters share a year — the year-prefix dedupe must
    only apply to annual frames."""
    from crible.providers.audited import merge_audited

    primary = {("income", "quarterly"): pd.DataFrame({"period": ["2024-03-30"], "TotalRevenue": [1.0]})}
    fallback = {("income", "quarterly"): pd.DataFrame({"period": ["2024-06-29"], "TotalRevenue": [2.0]})}
    merged = merge_audited(primary, fallback)
    assert sorted(merged[("income", "quarterly")]["period"].astype(str)) == [
        "2024-03-30",
        "2024-06-29",
    ]


def test_fr016_audited_deep_history_reaches_the_final_snapshot(tmp_path) -> None:
    """8 audited fiscal years must survive to the FINAL snapshot rows — with
    growth and 3y CAGR resolving — including when a 2-period yfinance frame
    sits on top (the reconcile union, guarded end to end)."""
    revenues = [10e9 * (1.05**i) for i in range(8)]
    periods = [f"{2018 + i}-12-28" for i in range(8)]
    income = pd.DataFrame(
        {"period": periods, "TotalRevenue": revenues, "NetIncome": [r * 0.1 for r in revenues]}
    )
    write_raw_statement(
        tmp_path,
        symbol="DEEP",
        provider="edgar",
        statement_type="income",
        freq="annual",
        frame=income,
        fetched_at=1.0,
    )

    snapshot = build_snapshot(tmp_path, symbols=["DEEP"])
    assert len(snapshot) == 8
    latest = snapshot.iloc[-1]
    assert latest["revenue_cagr_3y"] == pytest.approx(0.05)
    assert latest["revenue_growth"] == pytest.approx(0.05)

    # a shallow scraped frame on top must not shadow the audited depth —
    # yfinance labels the same fiscal years -12-31 (align_periods matches)
    scraped = pd.DataFrame(
        {
            "period": ["2024-12-31", "2025-12-31"],
            "TotalRevenue": revenues[-2:],
            "NetIncome": [r * 0.1 for r in revenues[-2:]],
        }
    )
    write_raw_statement(
        tmp_path,
        symbol="DEEP",
        provider="yfinance",
        statement_type="income",
        freq="annual",
        frame=scraped,
        fetched_at=2.0,
    )
    snapshot = build_snapshot(tmp_path, symbols=["DEEP"])
    assert len(snapshot) == 8
    assert snapshot.iloc[-1]["revenue_growth"] == pytest.approx(0.05)


def test_fr016_debt_current_maps_to_the_sided_canonical_column() -> None:
    facts = {
        "facts": {
            "us-gaap": {
                "DebtCurrent": {"units": {"USD": [_fact(None, "2023-12-30", 3e8)]}},
            }
        }
    }
    frames = facts_to_frames(facts)
    assert frames[("balance", "annual")].loc[0, "CurrentDebt"] == 3e8


def test_fr016_period_end_share_count_maps_to_the_market_cap_base() -> None:
    """CommonStockSharesOutstanding (instant, unit shares) → OrdinarySharesNumber
    → canonical shares_outstanding_end; the weighted average stays EPS-only."""
    from crible.compute.canonical import build_canonical

    facts = {
        "facts": {
            "us-gaap": {
                "CommonStockSharesOutstanding": {
                    "units": {"shares": [_fact(None, "2024-09-28", 15_116_786_000.0)]}
                },
                "WeightedAverageNumberOfSharesOutstandingBasic": {
                    "units": {"shares": [_fact("2023-10-01", "2024-09-28", 15_343_783_000.0)]}
                },
            }
        }
    }
    canonical = build_canonical(facts_to_frames(facts))
    assert canonical.loc["2024-09-28", "shares_outstanding_end"] == 15_116_786_000.0
    assert canonical.loc["2024-09-28", "shares_outstanding"] == 15_343_783_000.0


def _http_error(status: int):
    import httpx

    request = httpx.Request("GET", "https://data.sec.gov/api/xbrl/companyfacts/CIK.json")
    return httpx.HTTPStatusError(
        f"{status}", request=request, response=httpx.Response(status, request=request)
    )


def test_fr016_bulk_serves_every_share_class_of_a_cik(tmp_path, monkeypatch) -> None:
    from crible.ingest.service import run_edgar_bulk

    from tests.test_fsds import _us_universe

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["GOOG", "GOOGL"])
    zip_path = _bulk_zip(tmp_path, {"CIK0001652044.json": COMPANYFACTS})
    run_edgar_bulk(zip_path=zip_path, ticker_map={"GOOG": 1652044, "GOOGL": 1652044}, download=False)
    for symbol in ("GOOG", "GOOGL"):
        assert list(tmp_path.glob(f"raw/provider=edgar/symbol={symbol}/*.parquet")), symbol


def test_fr016_a_4xx_on_one_cik_skips_it_instead_of_stalling_the_cycle(tmp_path, monkeypatch) -> None:
    """A CIK with no companyfacts (404) used to abort the cycle unstamped —
    every following run hit it first and never reached the rest."""
    import duckdb as _duckdb

    from crible.ingest.service import run_edgar_cycle

    from tests.test_fsds import _us_universe

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["AAA", "BBB", "CCC"])

    class Client:
        def companyfacts(self, cik):
            if cik == 2:
                raise _http_error(404)
            return COMPANYFACTS

    outcome = run_edgar_cycle(limit=10, client=Client(), ticker_map={"AAA": 1, "BBB": 2, "CCC": 3})
    assert sorted(outcome["enriched"]) == ["AAA", "CCC"]
    assert outcome["outage"] is None
    con = _duckdb.connect(str(tmp_path / "crible.duckdb"))
    stamped = con.execute("SELECT last_fetched_at FROM edgar_tasks WHERE symbol = 'BBB'").fetchone()[0]
    con.close()
    assert stamped is not None  # not due again next run


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_fr016_rate_limit_or_server_error_still_stops_the_cycle(tmp_path, monkeypatch, status) -> None:
    """403 is how the SEC turns away a client it does not accept (measured on
    2026-12-22: www.sec.gov, a User-Agent without a contact). Each refusal
    counted as « this CIK has no facts », fetched for the next 90 days."""
    from crible.ingest.service import run_edgar_cycle

    from tests.test_fsds import _us_universe

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["AAA", "BBB"])
    calls = []

    class Client:
        def companyfacts(self, cik):
            calls.append(cik)
            raise _http_error(status)

    outcome = run_edgar_cycle(limit=10, client=Client(), ticker_map={"AAA": 1, "BBB": 2})
    assert outcome["outage"] is not None
    assert len(calls) == 1


def test_fr016_a_reassigned_ticker_follows_its_new_cik(tmp_path, monkeypatch) -> None:
    import time as _time

    import duckdb as _duckdb

    from crible.ingest.enrich._base import EDGAR_SCHEMA
    from crible.ingest.service import run_edgar_cycle

    from tests.test_fsds import _us_universe

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["XYZ"])
    con = _duckdb.connect(str(tmp_path / "crible.duckdb"))
    con.execute(EDGAR_SCHEMA)
    con.execute("INSERT INTO edgar_tasks VALUES ('XYZ', 111, ?)", [_time.time()])
    con.close()
    # the old issuer's raw is there too — its stamp must not re-seed freshness
    from crible.ingest.raw import write_raw_statement

    write_raw_statement(
        tmp_path,
        symbol="XYZ",
        provider="edgar",
        statement_type="income",
        freq="annual",
        frame=pd.DataFrame({"period": ["2024"], "TotalRevenue": [1.0]}),
        fetched_at=_time.time(),
    )
    calls = []

    class Client:
        def companyfacts(self, cik):
            calls.append(cik)
            return COMPANYFACTS

    run_edgar_cycle(limit=10, client=Client(), ticker_map={"XYZ": 222})
    assert calls == [222]  # the old issuer's freshness does not carry over


def test_fr016_a_dropped_bulk_download_leaves_no_partial(tmp_path) -> None:
    class Stream:
        status_code = 200

        def raise_for_status(self):
            pass

        def iter_bytes(self, chunk_size=0):
            yield b"PK partial"
            raise ConnectionError("connection reset")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class Http:
        def stream(self, method, url, headers=None):
            return Stream()

    with pytest.raises(ConnectionError):
        EdgarClient(http=Http(), user_agent="test").download_bulk(tmp_path / "companyfacts.zip")
    assert list(tmp_path.iterdir()) == []


def test_fr016_a_bulk_download_past_the_ceiling_is_refused(tmp_path, monkeypatch) -> None:
    class Stream:
        status_code = 200

        def raise_for_status(self):
            pass

        def iter_bytes(self, chunk_size=0):
            for _ in range(10):
                yield b"x" * 16

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class Http:
        def stream(self, method, url, headers=None):
            return Stream()

    monkeypatch.setattr("crible.providers.edgar.MAX_BULK_BYTES", 64)
    with pytest.raises(RuntimeError, match="larger than"):
        EdgarClient(http=Http(), user_agent="test").download_bulk(tmp_path / "companyfacts.zip")
    assert list(tmp_path.iterdir()) == []  # no partial left behind


@pytest.mark.parametrize("answer", [b"", b"<html>Request Rate Threshold Exceeded</html>"])
def test_fr016_a_bulk_answer_that_is_no_archive_keeps_the_last_good_one(tmp_path, answer) -> None:
    class Stream:
        def raise_for_status(self):
            pass

        def iter_bytes(self, chunk_size=0):
            yield answer

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class Http:
        def stream(self, method, url, headers=None):
            return Stream()

    archive = tmp_path / "companyfacts.zip"
    archive.write_bytes(b"last-good")
    with pytest.raises(RuntimeError, match="companyfacts.zip: the answer is"):
        EdgarClient(http=Http(), user_agent="test").download_bulk(archive)
    assert [f.read_bytes() for f in tmp_path.iterdir()] == [b"last-good"]


def test_fr016_the_ticker_directory_is_mirrored_daily(tmp_path) -> None:
    """The loop asks for company_tickers.json every cycle: one download a day."""
    import json

    class Response:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            pass

        def iter_bytes(self, chunk_size=0):
            yield json.dumps({"0": {"ticker": "AAPL", "cik_str": 320193}}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class Http:
        def __init__(self) -> None:
            self.calls = 0

        def stream(self, method, url, headers=None):
            self.calls += 1
            return Response()

    http = Http()
    client = EdgarClient(http=http, user_agent="test", cache_dir=tmp_path)
    assert client.company_tickers() == {"AAPL": 320193}
    assert client.company_tickers() == {"AAPL": 320193}
    assert http.calls == 1


def test_fr016_a_refused_user_agent_falls_back_to_the_ticker_mirror() -> None:
    """www.sec.gov 403s the default User-Agent (no contact address): EDGAR
    was dead out of the box. The same directory is read from the mirror."""
    import httpx

    seen: list[str] = []

    class Http:
        def get(self, url, headers=None):
            seen.append(url)
            request = httpx.Request("GET", url)
            if "sec.gov" in url:
                return httpx.Response(403, request=request)
            return httpx.Response(200, request=request, json={"0": {"ticker": "AAPL", "cik_str": 320193}})

    client = EdgarClient(http=Http(), user_agent="crible-screener")
    assert client.company_tickers() == {"AAPL": 320193}
    assert "huggingface.co" in seen[-1]


def test_fr016_net_income_falls_back_to_the_common_shareholder_concept() -> None:
    """Booking tags NetIncomeLossAvailableToCommonStockholdersBasic only since
    2016: its P/E was empty."""
    fy = {"start": "2025-01-01", "end": "2025-12-31", "form": "10-K", "fp": "FY", "filed": "2026-02-01"}
    facts = {
        "facts": {
            "us-gaap": {
                "NetIncomeLossAvailableToCommonStockholdersBasic": {"units": {"USD": [{**fy, "val": 5.4e9}]}},
                "ProfitLoss": {"units": {"USD": [{**fy, "val": 5.5e9}]}},
            }
        }
    }
    income = facts_to_frames(facts)[("income", "annual")].set_index("period")
    assert income.loc["2025-12-31", "NetIncome"] == 5.4e9
    both = {
        "facts": {
            "us-gaap": {
                **facts["facts"]["us-gaap"],
                "NetIncomeLoss": {"units": {"USD": [{**fy, "val": 5.3e9}]}},
            }
        }
    }
    assert (
        facts_to_frames(both)[("income", "annual")].set_index("period").loc["2025-12-31", "NetIncome"]
        == 5.3e9
    )


def test_fr016_share_classes_share_a_cik_but_warrants_do_not() -> None:
    """GOOG/GOOGL both get the filing; DAVEW (a warrant on DAVE's CIK) does
    not — its price on the parent's statements read a P/E of 0.07."""
    from crible.ingest.enrich.us import symbols_by_cik

    by_cik = symbols_by_cik({"GOOG": 1652044, "GOOGL": 1652044, "DAVE": 1841408, "DAVEW": 1841408})
    assert sorted(by_cik[1652044]) == ["GOOG", "GOOGL"]
    assert by_cik[1841408] == ["DAVE"]


def _usd(*facts):
    return {"units": {"USD": list(facts)}}


def test_fr016_an_amended_report_replaces_the_figures_it_corrects() -> None:
    """A 10-K/A restates the year: its figures were ignored, so the superseded
    ones stayed. What the amendment does not repeat still comes from the 10-K."""
    amended = {"form": "10-K/A", "filed": "2025-03-01"}
    facts = {
        "facts": {
            "us-gaap": {
                "Revenues": _usd(
                    _fact("2024-01-01", "2024-12-31", 100.0, filed="2025-02-01"),
                    _fact("2024-01-01", "2024-12-31", 90.0, **amended),
                ),
                "NetIncomeLoss": _usd(
                    _fact("2024-01-01", "2024-12-31", -7.0, **amended),
                    _fact("2024-01-01", "2024-12-31", 5.0, filed="2025-02-01"),
                ),
                "Assets": _usd(
                    _fact(None, "2024-12-31", 500.0, filed="2025-02-01"),
                    _fact(None, "2024-12-31", 480.0, **amended),
                ),
                "OperatingIncomeLoss": _usd(_fact("2024-01-01", "2024-12-31", 12.0, filed="2025-02-01")),
            }
        }
    }
    frames = facts_to_frames(facts)
    income = frames[("income", "annual")].set_index("period").loc["2024-12-31"]
    assert (income["TotalRevenue"], income["NetIncome"]) == (90.0, -7.0)
    assert income["OperatingIncome"] == 12.0
    assert frames[("balance", "annual")]["TotalAssets"].tolist() == [480.0]


def test_fr016_the_quarter_ends_of_an_amended_report_are_not_fiscal_years() -> None:
    """The restatement note of a 10-K/A repeats the balance of each quarter:
    taken as years, they would push the oldest real ones out of the window."""
    years = [str(y) for y in range(2017, 2025)]
    revenue = [_fact(f"{y}-01-01", f"{y}-12-31", 1.0, filed=f"{int(y) + 1}-02-01") for y in years]
    assets = [_fact(None, f"{y}-12-31", 2.0, filed=f"{int(y) + 1}-02-01") for y in years]
    revenue.append(_fact("2024-01-01", "2024-12-31", 3.0, form="10-K/A", filed="2025-06-01"))
    assets += [
        _fact(None, end, 4.0, form="10-K/A", filed="2025-06-01")
        for end in ("2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31")
    ]
    frames = facts_to_frames({"facts": {"us-gaap": {"Revenues": _usd(*revenue), "Assets": _usd(*assets)}}})
    balance = frames[("balance", "annual")].set_index("period")["TotalAssets"]
    assert list(balance.index) == [f"{y}-12-31" for y in years]
    assert balance["2024-12-31"] == 4.0
    assert frames[("income", "annual")]["TotalRevenue"].tolist() == [1.0] * 7 + [3.0]


def test_a_document_the_parser_trips_on_is_skipped(tmp_path, monkeypatch) -> None:
    """One issuer with figures no one had thought of ended the sweep, and was at the
    head of every cycle."""
    from crible.ingest.service import run_edgar_bulk, run_edgar_cycle
    from crible.providers import edgar

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["A", "AAPL"])
    read = edgar.facts_to_frames

    def trips(facts):
        if facts.get("broken"):
            raise TypeError("unsupported operand")
        return read(facts)

    monkeypatch.setattr(edgar, "facts_to_frames", trips)
    tickers = {"A": 1090872, "AAPL": 320193}
    documents = {"CIK0001090872.json": {"broken": True}, "CIK0000320193.json": COMPANYFACTS}

    class Client:
        def companyfacts(self, cik):
            return documents[f"CIK{int(cik):010d}.json"]

    outcome = run_edgar_cycle(limit=5, client=Client(), ticker_map=tickers)
    assert outcome["enriched"] == ["AAPL"] and outcome["outage"] is None
    archive = _bulk_zip(tmp_path, documents)
    assert run_edgar_bulk(zip_path=archive, ticker_map=tickers, download=False)["enriched"] == 1
