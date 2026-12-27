"""Whose filings a listing's audited files are, and when they were last checked.

A ticker changes hands. Neither the raw files nor their stamps say whose they
are: the figures and the freshness of the former company went to the next one.
"""

from __future__ import annotations

import time

import duckdb
import pandas as pd
import pytest

from crible.ingest.raw import RawInventory, newest_raw_file, write_raw_statement
from crible.ingest.service import run_edgar_bulk, run_edgar_cycle, run_esef_cycle, run_esef_sweep

from tests.test_fr010_esef import _DeepClient, _seed_sweep_universe
from tests.test_fr016_edgar import COMPANYFACTS, _bulk_zip
from tests.test_fsds import _fsds_zip, _QuarterHttp, _us_universe

DAY = 86400.0
FORMER, NEXT = "LEIFORMER00000000001", "LEINEXT0000000000001"
ISIN = "NL0011540547"  # ABN.AS in the fixture universe


class _Filers:
    """filings.xbrl.org with one filing per filer, and the LEIs it was asked."""

    def __init__(self, **revenue: float) -> None:
        self.revenue, self.asked = revenue, []

    def _filing(self, lei: str) -> dict:
        return {"attributes": {"json_url": f"/{lei}/2025-12-31/x.json", "period_end": "2025-12-31"}}

    def filings_index(self, page_size: int = 100, page_number: int = 1):
        return ([self._filing(lei) for lei in (FORMER, NEXT)], 2) if page_number == 1 else ([], 2)

    def filings_for_lei(self, lei):
        self.asked.append(lei)
        return [self._filing(lei)]

    def fetch_xbrl_json(self, filing):
        lei = filing["attributes"]["json_url"].split("/")[1]
        year = 2024 if lei == FORMER else 2025
        dimensions = {
            "concept": "ifrs-full:Revenue",
            "period": f"{year}-01-01T00:00:00/{year + 1}-01-01T00:00:00",
        }
        return {"facts": {"r": {"value": "100" if lei == FORMER else "10", "dimensions": dimensions}}}


def _fresh_database(tmp_path, monkeypatch) -> None:
    """What every CI run starts from: the raw layer, without the database."""
    (tmp_path / "crible.duckdb").unlink(missing_ok=True)
    _seed_sweep_universe(tmp_path, monkeypatch)


def _esef_revenue(tmp_path) -> dict[str, float]:
    """What the raw layer keeps, whoever it is of."""
    path = newest_raw_file(tmp_path / "raw" / "provider=esef" / "symbol=ABN.AS", "income", "annual")
    frame = pd.read_parquet(path)
    return dict(zip(frame["period"], frame["TotalRevenue"]))


def test_a_reassigned_ticker_takes_the_filings_of_its_new_issuer(tmp_path, monkeypatch) -> None:
    for run in (run_esef_cycle, run_esef_sweep):
        for fresh in (False, True):
            data = tmp_path / f"{run.__name__}-{fresh}"
            data.mkdir()
            _seed_sweep_universe(data, monkeypatch)
            run(limit=10, client=_Filers(), mapping={ISIN: FORMER}, history=1)
            assert _esef_revenue(data) == {"2024": 100.0}

            if fresh:
                _fresh_database(data, monkeypatch)
            client = _Filers()
            run(limit=10, client=client, mapping={ISIN: NEXT}, history=2)
            assert client.asked == [NEXT], (run.__name__, fresh)
            # no year of the former company in the history of the next one
            assert _esef_revenue(data) == {"2025": 10.0}, (run.__name__, fresh)


def test_a_filer_out_of_the_mapping_is_not_asked_for(tmp_path, monkeypatch) -> None:
    _seed_sweep_universe(tmp_path, monkeypatch)
    run_esef_cycle(limit=10, client=_Filers(), mapping={ISIN: FORMER}, history=1)
    client = _Filers()
    run_esef_cycle(limit=10, client=client, mapping={}, history=3)
    assert client.asked == []


def test_an_unchanged_filing_is_checked_once_a_quarter_not_every_night(tmp_path, monkeypatch) -> None:
    """The raw file of an unchanged filing keeps its first stamp, and the
    stamp was all the next night had: the same 1,500 listings were due every
    night, and those behind them never."""
    _seed_sweep_universe(tmp_path, monkeypatch)
    mapping = {ISIN: NEXT}
    run_esef_sweep(limit=10, client=_Filers(), mapping=mapping, history=2)
    path = RawInventory.scan(tmp_path).files("esef", "ABN.AS")[("income", "annual")]
    old = int((time.time() - 100 * DAY) * 1000)
    path.rename(path.with_name(f"income-annual-{old:015d}.parquet"))
    (tmp_path / "issuers.parquet").unlink()  # the archive published before it existed

    asked = []
    for _ in range(3):
        _fresh_database(tmp_path, monkeypatch)
        client = _Filers()
        run_esef_sweep(limit=10, client=client, mapping=mapping, history=2)
        asked.append(client.asked)
    assert asked == [[NEXT], [], []]
    # the file itself was not written again: nothing to compute, nothing to publish
    assert len(list(path.parent.glob("*.parquet"))) == 1


def test_a_dead_filing_is_remembered_on_a_fresh_database(tmp_path, monkeypatch) -> None:
    class Gone(_Filers):
        def fetch_xbrl_json(self, filing):
            error = RuntimeError("404")
            error.response = type("R", (), {"status_code": 404})()
            raise error

    asked = []
    for _ in range(2):
        _fresh_database(tmp_path, monkeypatch)
        client = Gone()
        run_esef_sweep(limit=10, client=client, mapping={ISIN: NEXT}, history=2)
        asked.append(client.asked)
    assert asked == [[NEXT], []]


def test_the_first_night_adopts_what_is_published(tmp_path, monkeypatch) -> None:
    """The archive says nothing of the issuers: its files are taken for those
    of today's, as they were until then. Nothing is fetched or written again."""
    _seed_sweep_universe(tmp_path, monkeypatch)
    write_raw_statement(
        tmp_path,
        symbol="ABN.AS",
        provider="esef",
        statement_type="income",
        freq="annual",
        frame=pd.DataFrame({"period": ["2024"], "TotalRevenue": [100.0], "_history_depth": [3]}),
        fetched_at=time.time() - 10 * DAY,
    )
    client = _Filers()
    run_esef_sweep(limit=10, client=client, mapping={ISIN: FORMER}, history=3)
    assert client.asked == []
    # and from that night on, a ticker that changes hands is seen
    _fresh_database(tmp_path, monkeypatch)
    run_esef_sweep(limit=10, client=client, mapping={ISIN: NEXT}, history=1)
    assert _esef_revenue(tmp_path) == {"2025": 10.0}


# ----------------------------------------------------------------------- the US


def _edgar(cik: int, revenue: float) -> dict:
    fact = {"form": "10-K", "fy": 2025, "fp": "FY", "filed": "2026-02-01", "accn": "1"}
    values = [{**fact, "start": "2025-01-01", "end": "2025-12-31", "val": revenue}]
    return {"cik": cik, "facts": {"us-gaap": {"Revenues": {"units": {"USD": values}}}}}


def _us_night(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    (tmp_path / "crible.duckdb").unlink(missing_ok=True)
    _us_universe(tmp_path, ["ABC"])


def test_a_new_cik_does_not_inherit_the_freshness_of_the_raw_files(tmp_path, monkeypatch) -> None:
    class Sec:
        asked: list[int] = []

        def companyfacts(self, cik):
            self.asked.append(cik)
            return _edgar(cik, 1000.0 * cik)

    for cik in (1, 2):
        _us_night(tmp_path, monkeypatch)
        run_edgar_cycle(limit=5, client=Sec(), ticker_map={"ABC": cik})
    assert Sec.asked == [1, 2]
    path = RawInventory.scan(tmp_path).files("edgar", "ABC")[("income", "annual")]
    assert pd.read_parquet(path)["TotalRevenue"].tolist() == [2000.0]


def test_the_bulk_leaves_no_statement_of_the_former_issuer(tmp_path, monkeypatch) -> None:
    """The new company files no cash flow: that of the former one stayed."""
    for cik, facts in ((320193, COMPANYFACTS), (2, _edgar(2, 7.0))):
        _us_night(tmp_path, monkeypatch)
        archive = _bulk_zip(tmp_path, {f"CIK{cik:010d}.json": facts})
        run_edgar_bulk(zip_path=archive, ticker_map={"ABC": cik}, download=False)
    assert set(RawInventory.scan(tmp_path).files("edgar", "ABC")) == {("income", "annual")}


def test_the_fsds_history_does_not_cross_issuers(tmp_path, monkeypatch) -> None:
    from crible.ingest.service import run_fsds

    bodies = {
        "2024q1": _fsds_zip(["20221231", "20211231"], cik="1", revenue0=500.0),
        "2024q2": _fsds_zip(["20231231"], cik="2", revenue0=9.0),
    }
    for cik, quarter in ((1, (2024, 1)), (2, (2024, 2))):
        _us_night(tmp_path, monkeypatch)
        run_fsds([quarter], ticker_map={"ABC": cik}, http=_QuarterHttp(bodies))
    path = RawInventory.scan(tmp_path).files("edgar-fsds", "ABC")[("income", "annual")]
    assert pd.read_parquet(path)["period"].tolist() == ["2023-12-31"]


def test_a_deep_history_is_still_found_on_the_next_night(tmp_path, monkeypatch) -> None:
    _seed_sweep_universe(tmp_path, monkeypatch)
    run_esef_sweep(limit=5, client=_DeepClient(FORMER), mapping={ISIN: FORMER}, history=3)
    _fresh_database(tmp_path, monkeypatch)
    again = _DeepClient(FORMER)
    run_esef_sweep(limit=5, client=again, mapping={ISIN: FORMER}, history=3)
    assert again.json_fetches == 0
    con = duckdb.connect(str(tmp_path / "crible.duckdb"))
    assert con.execute("SELECT history_depth FROM esef_tasks WHERE symbol = 'ABN.AS'").fetchone() == (3,)
    con.close()


def test_the_log_travels_with_the_raw_layer(tmp_path) -> None:
    from crible.dataset import held_data, is_dataset_file
    from crible.ingest.enrich.issuers import ISSUERS_NAME, IssuerLog

    issuers = IssuerLog(tmp_path)
    issuers.save()
    assert held_data(tmp_path) is None  # nothing to say, nothing written
    issuers.check("esef", "A", FORMER, 5.0, 3)
    issuers.check("edgar", "B", 7, 6.0)
    issuers.save()
    assert is_dataset_file(ISSUERS_NAME)
    assert IssuerLog(tmp_path).rows == issuers.rows

    (tmp_path / ISSUERS_NAME).write_bytes(b"not a table")
    assert IssuerLog(tmp_path).rows == {}  # as an archive from before the log


# ---------------------------------------- the files of the former issuer, until then


def _raw(data, provider: str, symbol: str = "ABC", revenue: float = 5.0, at: float = 0.0) -> None:
    write_raw_statement(
        data,
        symbol=symbol,
        provider=provider,
        statement_type="income",
        freq="annual",
        frame=pd.DataFrame({"period": ["2024"], "TotalRevenue": [revenue]}),
        fetched_at=at or time.time() - DAY,
    )


def _sources(data, symbol: str = "ABC") -> list[str]:
    """The sources that the raw layer keeps files of, whoever they are of."""
    files = data.glob(f"raw/provider=*/symbol={symbol}/*.parquet")
    return sorted({file.parts[-3].removeprefix("provider=") for file in files})


def _read(data, symbol: str = "ABC") -> list[str]:
    """Those that a reader has."""
    return sorted(p for p, s in RawInventory.scan(data).entries if s == symbol)


class _Refusal(RuntimeError):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.response = type("R", (), {"status_code": status})()


class _Sec:
    def __init__(self, error: Exception | None = None) -> None:
        self.error, self.asked = error, []

    def companyfacts(self, cik):
        self.asked.append(cik)
        if self.error:
            raise self.error
        return _edgar(cik, 1000.0 * cik)


def _reassigned(tmp_path, monkeypatch) -> None:
    """ABC was CIK 1, with files of every provider, on the last night."""
    _us_night(tmp_path, monkeypatch)
    run_edgar_cycle(limit=5, client=_Sec(), ticker_map={"ABC": 1})
    for provider in ("yfinance", "defeatbeta", "edgar-fsds"):
        _raw(tmp_path, provider)


def test_a_reassignment_takes_away_the_figures_of_every_source(tmp_path, monkeypatch) -> None:
    """Only the files of the SEC went: the 2024 revenue Yahoo had for the
    former company stood next to the 2025 one of the new."""
    from crible.compute.snapshot import build_snapshot
    from crible.ingest.queue import CrawlQueue
    from crible.ingest.service import restore_queue_from_raw

    _reassigned(tmp_path, monkeypatch)
    con = duckdb.connect(str(tmp_path / "crible.duckdb"))  # the ingest loop keeps its database
    CrawlQueue(con).mark_done("ABC", time.time())
    con.close()

    assert run_edgar_cycle(limit=5, client=_Sec(), ticker_map={"ABC": 2})["enriched"] == ["ABC"]
    assert _sources(tmp_path) == ["edgar"]
    rows = build_snapshot(tmp_path, symbols=["ABC"])
    assert rows["revenue"].tolist() == [2000.0]
    con = duckdb.connect(str(tmp_path / "crible.duckdb"))
    restore_queue_from_raw(con, tmp_path)
    assert CrawlQueue(con).next_batch(time.time(), 5) == ["ABC"]  # Yahoo is asked again
    con.close()


def test_a_reassigned_ticker_loses_the_price_imported_for_the_former_company(tmp_path, monkeypatch) -> None:
    """The new company was priced at the last close of the former one."""
    from crible.ingest.price_import import load_prices_latest, prices_latest_path
    from crible.ingest.prices import price_gap_symbols

    _reassigned(tmp_path, monkeypatch)
    quotes = pd.DataFrame({"symbol": ["ABC", "XYZ"], "close": [3.0, 4.0], "price_asof": ["2026-12-01"] * 2})
    quotes.to_parquet(prices_latest_path(tmp_path), index=False)
    run_edgar_cycle(limit=5, client=_Sec(ConnectionError("down")), ticker_map={"ABC": 2})
    assert set(load_prices_latest(tmp_path)["symbol"]) == {"XYZ"}  # already before the answer
    run_edgar_cycle(limit=5, client=_Sec(), ticker_map={"ABC": 2})
    assert set(load_prices_latest(tmp_path)["symbol"]) == {"XYZ"}
    assert price_gap_symbols(tmp_path) == ["ABC"]


def test_nothing_goes_before_the_source_has_answered(tmp_path, monkeypatch) -> None:
    _reassigned(tmp_path, monkeypatch)
    kept = _sources(tmp_path)
    for error in (ConnectionError("no route to host"), _Refusal(503), ValueError("no usable body")):
        for fresh in (True, False):
            if fresh:
                _us_night(tmp_path, monkeypatch)
            sec = _Sec(error)
            run_edgar_cycle(limit=5, client=sec, ticker_map={"ABC": 2})
            assert sec.asked == [2] and _sources(tmp_path) == kept, (error, fresh)
            assert _read(tmp_path) == [], (error, fresh)
    # the bulk, out of time before its first company
    _us_night(tmp_path, monkeypatch)
    archive = _bulk_zip(tmp_path, {"CIK0000000002.json": _edgar(2, 7.0)})
    ticks = iter([0.0, 0.0, *[99.0] * 50])
    monkeypatch.setattr("crible.ingest.enrich.us.time.monotonic", lambda: next(ticks))
    outcome = run_edgar_bulk(zip_path=archive, ticker_map={"ABC": 2}, download=False, time_budget_seconds=10)
    assert outcome["stopped"] == "budget" and _sources(tmp_path) == kept

    # and the night it answers, on whatever database
    run_edgar_cycle(limit=5, client=_Sec(), ticker_map={"ABC": 2})
    assert _sources(tmp_path) == ["edgar"]


def test_an_issuer_that_has_filed_nothing_is_an_answer(tmp_path, monkeypatch) -> None:
    def cycle(data):
        run_edgar_cycle(limit=5, client=_Sec(_Refusal(404)), ticker_map={"ABC": 2})

    def bulk(data):
        run_edgar_bulk(zip_path=_bulk_zip(data, {}), ticker_map={"ABC": 2}, download=False)

    for night in (cycle, bulk):
        data = tmp_path / night.__name__
        data.mkdir()
        _reassigned(data, monkeypatch)
        night(data)
        assert _sources(data) == [], night.__name__


def test_a_document_of_the_bulk_that_cannot_be_read_is_no_answer(tmp_path, monkeypatch) -> None:
    import zipfile

    _reassigned(tmp_path, monkeypatch)
    kept = _sources(tmp_path)
    archive = tmp_path / "broken.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("CIK0000000002.json", '{"facts": ')
    run_edgar_bulk(zip_path=archive, ticker_map={"ABC": 2}, download=False)
    assert _sources(tmp_path) == kept


def test_the_filings_of_a_former_issuer_stay_while_the_index_is_down(tmp_path, monkeypatch) -> None:
    class Down(_Filers):
        def filings_index(self, page_size: int = 100, page_number: int = 1):
            raise TimeoutError("handshake")

        def filings_for_lei(self, lei):
            raise TimeoutError("handshake")

    class Beyond(_Filers):
        """The new issuer is on no page the sweep reaches."""

        def filings_index(self, page_size: int = 100, page_number: int = 1):
            return [], 0

    class Nothing(Beyond):
        def filings_for_lei(self, lei):
            return []

    _seed_sweep_universe(tmp_path, monkeypatch)
    run_esef_sweep(limit=10, client=_Filers(), mapping={ISIN: FORMER}, history=2)
    _raw(tmp_path, "yfinance", "ABN.AS")
    for budget in (None, 0.0):
        _fresh_database(tmp_path, monkeypatch)
        client = Down() if budget is None else _Filers()
        run_esef_sweep(limit=10, client=client, mapping={ISIN: NEXT}, history=2, time_budget_seconds=budget)
        assert _esef_revenue(tmp_path) == {"2024": 100.0}
        assert _sources(tmp_path, "ABN.AS") == ["esef", "yfinance"]

    _fresh_database(tmp_path, monkeypatch)
    run_esef_sweep(limit=10, client=Beyond(), mapping={ISIN: NEXT}, history=2)
    assert _esef_revenue(tmp_path) == {"2025": 10.0}
    assert _sources(tmp_path, "ABN.AS") == ["esef"]

    _fresh_database(tmp_path, monkeypatch)
    run_esef_sweep(limit=10, client=Nothing(), mapping={ISIN: FORMER}, history=2)
    assert _sources(tmp_path, "ABN.AS") == []


def test_a_mapping_that_moves_everybody_is_not_believed(tmp_path, monkeypatch) -> None:
    """The listings that moved are left out until the owner accepts them; the
    whole source waited for them, every night, new companies included."""
    from crible.ingest.enrich.issuers import ACCEPT, MAX_MOVED_FLOOR
    from crible.ingest.service import _stage_outcomes

    symbols = [f"S{n:03d}" for n in range(200)]

    def night(moved: int) -> tuple[dict, _Sec]:
        (tmp_path / "crible.duckdb").unlink(missing_ok=True)
        _us_universe(tmp_path, [*symbols, "NEWCO"])
        sec = _Sec()
        mapping = {s: n + (1000 if n <= moved else 0) for n, s in enumerate(symbols, 1)}
        mapping |= {"NEWCO": 5000} if moved else {}
        return run_edgar_cycle(limit=500, client=sec, ticker_map=mapping), sec

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    night(0)
    log = pd.read_parquet(tmp_path / "issuers.parquet")
    files = {f: f.stat().st_mtime for f in tmp_path.glob("raw/*/*/*")}

    outcome, sec = night(MAX_MOVED_FLOOR + 1)
    assert "21 of 200 listings changed issuer at once" in outcome["left_out"]
    assert _stage_outcomes({"edgar": outcome})["edgar"].startswith("left_out: 21 of 200")
    assert outcome["outage"] is None and outcome["enriched"] == ["NEWCO"] and sec.asked == [5000]
    after = pd.read_parquet(tmp_path / "issuers.parquet")
    assert after[after["symbol"] != "NEWCO"].reset_index(drop=True).equals(log)
    assert {f: t for f, t in files.items() if f.stat().st_mtime != t} == {}

    assert night(MAX_MOVED_FLOOR + 1)[1].asked == []  # as long as nobody has accepted them
    monkeypatch.setenv(ACCEPT, "1")
    outcome, sec = night(MAX_MOVED_FLOOR + 1)
    assert outcome["left_out"] is None and len(sec.asked) == MAX_MOVED_FLOOR + 1

    monkeypatch.delenv(ACCEPT)
    outcome, sec = night(1)  # twenty go back to their first issuer
    assert outcome["left_out"] is None and len(sec.asked) == MAX_MOVED_FLOOR


def test_the_two_sources_of_the_sec_know_one_company(tmp_path, monkeypatch) -> None:
    """FSDS had the ticker as CIK 1 and EDGAR had never had it: EDGAR took
    CIK 2 for a first sight, FSDS had no report of it to put in the place of
    the old one, and the snapshot had a year of each company."""
    from crible.compute.snapshot import build_snapshot
    from crible.ingest.service import run_fsds

    def fsds(cik: int, body: bytes) -> None:
        run_fsds([(2024, 1)], ticker_map={"ABC": cik}, http=_QuarterHttp({"2024q1": body}))

    _us_night(tmp_path, monkeypatch)
    fsds(1, _fsds_zip(["20241231"], cik="1", revenue0=500.0))
    _us_night(tmp_path, monkeypatch)
    run_edgar_cycle(limit=5, client=_Sec(), ticker_map={"ABC": 2})
    fsds(2, _fsds_zip(["20241231"], cik="1", revenue0=500.0))
    assert _sources(tmp_path) == ["edgar"]
    assert build_snapshot(tmp_path, symbols=["ABC"])["revenue"].tolist() == [2000.0]


def test_what_this_run_crawled_is_of_the_new_company(tmp_path, monkeypatch) -> None:
    """The crawl comes before the audited sources: a listing whose new company
    has filed nothing yet had its fresh Yahoo figures deleted, and vanished."""
    from crible.ingest.queue import CrawlQueue

    for error in (None, _Refusal(404)):
        data = tmp_path / str(error)
        data.mkdir()
        _reassigned(data, monkeypatch)
        started = time.time() - 900
        _raw(data, "yfinance", revenue=70.0, at=started + 300)
        con = duckdb.connect(str(data / "crible.duckdb"))
        CrawlQueue(con).mark_done("ABC", time.time() - 600)
        con.close()
        run_edgar_cycle(limit=5, client=_Sec(error), ticker_map={"ABC": 2}, run_started=started)
        assert _sources(data) == (["yfinance"] if error else ["edgar", "yfinance"])
        (kept,) = data.glob("raw/provider=yfinance/symbol=ABC/*.parquet")
        assert pd.read_parquet(kept)["TotalRevenue"].tolist() == [70.0]
        con = duckdb.connect(str(data / "crible.duckdb"))
        assert CrawlQueue(con).next_batch(time.time(), 5) == []  # not to be crawled again
        con.close()


def test_what_an_earlier_job_crawled_is_of_the_former_company(tmp_path, monkeypatch) -> None:
    """The marathon of the afternoon crawled the ticker, the night gave it to
    another company: four hours old passed for « of this run »."""
    from crible.compute.snapshot import build_snapshot
    from crible.ingest.queue import CrawlQueue

    for started in (time.time() - 60, None):  # None: the loop, whose crawl has no beginning
        data = tmp_path / str(started)
        data.mkdir()
        _reassigned(data, monkeypatch)
        _raw(data, "yfinance", revenue=500.0, at=time.time() - 4 * 3600)
        con = duckdb.connect(str(data / "crible.duckdb"))
        CrawlQueue(con).mark_done("ABC", time.time() - 4 * 3600)
        con.close()
        run_edgar_cycle(limit=5, client=_Sec(), ticker_map={"ABC": 2}, run_started=started)
        assert _sources(data) == ["edgar"]
        assert build_snapshot(data, symbols=["ABC"])["revenue"].tolist() == [2000.0]
        con = duckdb.connect(str(data / "crible.duckdb"))
        assert CrawlQueue(con).next_batch(time.time(), 5) == ["ABC"]
        con.close()


def test_a_night_that_leaves_a_listing_out_does_not_mix_two_companies(tmp_path, monkeypatch) -> None:
    """Its SEC files stayed those of the former company, and the crawl of the
    same night put the Yahoo figures of the new one next to them."""
    from crible.ingest.enrich import issuers
    from crible.ingest.service import run_refresh

    from tests.test_fr001_universe import fixture_frame
    from tests.test_refresh import FakePriceProvider, FakeYfProvider

    class Sec(_Sec):
        def company_tickers(self):
            return {"ABC": 2}

    def night() -> dict:
        (tmp_path / "crible.duckdb").unlink()  # a runner has none
        frame = fixture_frame().dropna(subset=["symbol"]).head(1)
        return run_refresh(
            deadline_seconds=60,
            fetch_universe=lambda: frame.assign(symbol="ABC", country="United States", isin=None),
            provider=provider,
            price_provider=FakePriceProvider(),
            edgar_client=Sec(),
        )

    def yahoo() -> dict:
        found = tmp_path.glob("raw/provider=yfinance/symbol=ABC/income-*.parquet")
        return {file.name: file.read_bytes() for file in found}

    monkeypatch.setattr(issuers, "MAX_MOVED_FLOOR", 0)
    _us_night(tmp_path, monkeypatch)
    run_edgar_cycle(limit=5, client=_Sec(), ticker_map={"ABC": 1})
    _raw(tmp_path, "yfinance", revenue=1000.0, at=time.time() - 200 * DAY)
    before, provider = yahoo(), FakeYfProvider()

    result = night()
    assert provider.calls == ["ABC"] and "1 of 1 listings" in result["edgar"]["left_out"]
    assert yahoo() == before

    monkeypatch.setenv(issuers.ACCEPT, "1")
    result = night()
    assert result["edgar"]["enriched"] == ["ABC"] and provider.calls == ["ABC", "ABC"]
    assert len(yahoo()) == 1 and yahoo() != before  # of this night: the new company


class _DeadDocument(_Filers):
    """The filings of the next issuer are listed, their document is not served."""

    def __init__(self, status: int) -> None:
        super().__init__()
        self.status, self.pages = status, 0

    def filings_index(self, page_size: int = 100, page_number: int = 1):
        self.pages += 1
        return super().filings_index(page_size, page_number)

    def fetch_xbrl_json(self, filing):
        if NEXT in filing["attributes"]["json_url"]:
            if not self.status:
                return None
            raise _Refusal(self.status)
        return super().fetch_xbrl_json(filing)


def test_a_missing_document_says_nothing_of_a_new_issuer(tmp_path, monkeypatch) -> None:
    for run in (run_esef_cycle, run_esef_sweep):
        for status in (404, 500, 0):
            data = tmp_path / f"{run.__name__}-{status}"
            data.mkdir()
            _seed_sweep_universe(data, monkeypatch)
            run(limit=10, client=_Filers(), mapping={ISIN: FORMER}, history=2)
            _raw(data, "yfinance", "ABN.AS")
            for _ in range(2):  # and it is asked again the next night
                _fresh_database(data, monkeypatch)
                client = _DeadDocument(status)
                run(limit=10, client=client, mapping={ISIN: NEXT}, history=2)
                assert client.asked == [NEXT], (run.__name__, status)
                assert _sources(data, "ABN.AS") == ["esef", "yfinance"], (run.__name__, status)


def test_an_issuer_that_fails_does_not_keep_the_others_waiting(tmp_path, monkeypatch) -> None:
    """It is asked first, and it ended the run: every night the same."""
    other = "FR0000120073"

    class Unreachable(_DeadDocument):
        def filings_for_lei(self, lei):
            if lei == NEXT:
                self.asked.append(lei)
                raise _Refusal(500)
            return super().filings_for_lei(lei)

        def filings_index(self, page_size: int = 100, page_number: int = 1):
            filings, count = super().filings_index(page_size, page_number)
            return filings[::-1], count  # the newest is the one that fails

    for run in (run_esef_cycle, run_esef_sweep):
        for client in (_DeadDocument(500), Unreachable(500)):
            data = tmp_path / f"{run.__name__}-{type(client).__name__}"
            data.mkdir()
            _seed_sweep_universe(data, monkeypatch)
            run(limit=10, client=_Filers(), mapping={ISIN: FORMER}, history=2)
            con = duckdb.connect(str(data / "crible.duckdb"))
            con.execute("UPDATE companies SET isin = ? WHERE symbol = 'AIR.PA'", [other])
            con.close()
            outcome = run(limit=10, client=client, mapping={ISIN: NEXT, other: FORMER}, history=2)
            assert "AIR.PA" in outcome["enriched"], (run.__name__, client)
            assert "HTTP 500" in outcome["outage"]
            assert client.asked.count(NEXT) == 1

    # the same for the SEC: the new CIK is the first one due, every time
    class Half(_Sec):
        def companyfacts(self, cik):
            self.error = _Refusal(500) if cik == 2 else None
            return super().companyfacts(cik)

    _us_night(tmp_path, monkeypatch)
    run_edgar_cycle(limit=5, client=_Sec(), ticker_map={"ABC": 1})
    (tmp_path / "crible.duckdb").unlink()
    _us_universe(tmp_path, ["ABC", "XYZ"])
    outcome = run_edgar_cycle(limit=5, client=Half(), ticker_map={"ABC": 2, "XYZ": 3})
    assert outcome["enriched"] == ["XYZ"] and "HTTP 500" in outcome["outage"]


def test_a_bulk_with_no_listing_of_the_universe_ends_well(tmp_path, monkeypatch) -> None:
    _us_night(tmp_path, monkeypatch)
    outcome = run_edgar_bulk(zip_path=_bulk_zip(tmp_path, {}), ticker_map={"OTHER": 2}, download=False)
    assert outcome["enriched"] == 0 and outcome["unmatched"] == 1 and outcome["outage"] is None


def test_issuers_that_fail_leave_room_for_the_others(tmp_path, monkeypatch) -> None:
    """Five of them took the five places of the hour, and of every hour."""
    symbols = ["S1", "S2", "S3", "S4", "S5"]
    other = "FR0000120073"

    class Sec(_Sec):
        def companyfacts(self, cik):
            self.error = _Refusal(500) if cik < 100 else None
            return super().companyfacts(cik)

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, symbols)
    run_edgar_cycle(limit=5, client=_Sec(), ticker_map={s: n for n, s in enumerate(symbols, 101)})
    (tmp_path / "crible.duckdb").unlink()
    _us_universe(tmp_path, [*symbols, "ZZZ"])
    mapping = {s: n for n, s in enumerate(symbols, 1)} | {"ZZZ": 999}
    sec = Sec()
    assert run_edgar_cycle(limit=5, client=sec, ticker_map=mapping)["enriched"] == ["ZZZ"]
    assert len(sec.asked) == 5  # the places nobody else needs are theirs

    class Filers(_Filers):
        def filings_for_lei(self, lei):
            if lei == NEXT:
                raise _Refusal(500)
            return super().filings_for_lei(lei)

    data = tmp_path / "esef"
    data.mkdir()
    _seed_sweep_universe(data, monkeypatch)
    run_esef_cycle(limit=1, client=_Filers(), mapping={ISIN: FORMER}, history=1)
    con = duckdb.connect(str(data / "crible.duckdb"))
    con.execute("UPDATE companies SET isin = ? WHERE symbol = 'AIR.PA'", [other])
    con.close()
    outcome = run_esef_cycle(limit=1, client=Filers(), mapping={ISIN: NEXT, other: FORMER}, history=1)
    assert outcome["enriched"] == ["AIR.PA"]


def test_an_error_page_of_the_index_is_no_answer(tmp_path, monkeypatch) -> None:
    """« 200, errors: maintenance » read as « this filer has no filing »: the
    files of the former issuer went, and the new one was not asked again."""
    import json

    import httpx

    from crible.providers.esef import EsefClient

    pages = [{"errors": [{"title": "maintenance"}]}, {"data": None}, ["maintenance"]]
    for run in (run_esef_cycle, run_esef_sweep):
        for n, page in enumerate(pages):
            data = tmp_path / f"{run.__name__}-{n}"
            data.mkdir()
            _seed_sweep_universe(data, monkeypatch)
            run(limit=10, client=_Filers(), mapping={ISIN: FORMER}, history=2)
            before = pd.read_parquet(data / "issuers.parquet")
            transport = httpx.MockTransport(lambda request: httpx.Response(200, text=json.dumps(page)))  # noqa: B023
            with httpx.Client(transport=transport) as http:
                client = EsefClient(http=http, min_interval=0)
                outcome = run(limit=10, client=client, mapping={ISIN: NEXT}, history=2)
                with pytest.raises(RuntimeError, match="without a list"):
                    client.entities_index()
            assert "without a list" in outcome["outage"], (run.__name__, page)
            assert _esef_revenue(data) == {"2024": 100.0}
            after = pd.read_parquet(data / "issuers.parquet")
            assert after["next_issuer"].tolist() == [NEXT]  # nothing of the new one is known
            known = ["issuer", "checked_at", "history_depth", "since"]
            assert after[known].equals(before[known])


def test_a_company_left_out_does_not_use_up_the_limit_of_fsds(tmp_path, monkeypatch) -> None:
    """Its reports counted as enriched, and nothing was written: with a limit
    the listings behind it were never reached."""
    from crible.ingest.enrich import issuers
    from crible.ingest.service import run_fsds

    import io
    import zipfile

    def joined(*archives: bytes) -> bytes:
        texts: dict[str, list[str]] = {"sub.txt": [], "num.txt": []}
        for number, body in enumerate(archives):
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                for name, lines in texts.items():
                    text = archive.read(name).decode().replace("-000001", f"-00000{number}")
                    lines += text.splitlines()[1 if lines else 0 :]
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            for name, lines in texts.items():
                archive.writestr(name, "\n".join(lines) + "\n")
        return out.getvalue()

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(issuers, "MAX_MOVED_FLOOR", 0)
    _us_universe(tmp_path, ["ABC", "XYZ"])
    run_edgar_cycle(limit=5, client=_Sec(), ticker_map={"ABC": 1})
    body = joined(_fsds_zip(["20241231"], cik="2"), _fsds_zip(["20241231"], cik="3", revenue0=7.0))
    http = _QuarterHttp({"2024q1": body})
    outcome = run_fsds([(2024, 1)], ticker_map={"ABC": 2, "XYZ": 3}, http=http, limit=1)
    assert outcome["left_out"] and outcome["enriched"] == 1
    assert _sources(tmp_path, "XYZ") == ["edgar-fsds"] and _sources(tmp_path) == ["edgar"]


def test_two_companies_are_not_merged_while_the_new_one_does_not_answer(tmp_path, monkeypatch) -> None:
    """The former company's 100 of 2024 next to the 1,000 of 2025 that Yahoo has of the
    next one: 900 % of growth, and no year in common to tell them apart."""
    from crible.compute.snapshot import publish_incremental

    class Sec:
        def __init__(self, down: bool) -> None:
            self.down = down

        def companyfacts(self, cik):
            if self.down:
                raise RuntimeError("503")
            revenue = {"form": "10-K", "fp": "FY", "filed": "2025-02-01", "val": 100.0}
            revenue |= {"start": "2024-01-01", "end": "2024-12-31"}
            return {"facts": {"us-gaap": {"Revenues": {"units": {"USD": [revenue]}}}}}

    def night(cik: int, down: bool = False, started: float | None = None) -> dict[str, float]:
        (tmp_path / "crible.duckdb").unlink(missing_ok=True)
        _us_universe(tmp_path, ["XYZ"])
        run_edgar_cycle(limit=5, client=Sec(down), ticker_map={"XYZ": cik}, run_started=started)
        snapshot = publish_incremental(tmp_path)
        snapshot = pd.read_parquet(tmp_path / "snapshot/snapshot.parquet") if snapshot is None else snapshot
        return {p[:4]: r for p, r in zip(snapshot["period"], snapshot["revenue"], strict=True)}

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    assert night(1) == {"2024": 100.0}
    started = time.time()
    write_raw_statement(
        tmp_path,
        symbol="XYZ",
        provider="yfinance",
        statement_type="income",
        freq="annual",
        frame=pd.DataFrame([{"period": "2025-12-31", "TotalRevenue": 1000.0}]),
        fetched_at=time.time(),
    )
    assert night(2, down=True, started=started) == {"2025": 1000.0}
    # and back again, with nothing of its own that moved: the raw files are the same
    assert night(1) == {"2024": 100.0, "2025": 1000.0}
    assert night(2, down=True, started=started) == {"2025": 1000.0}
    # its own, with what was crawled since it has the ticker
    assert night(2) == {"2024": 100.0, "2025": 1000.0}
