"""Whose filings a listing's audited files are, and when they were last checked.

A ticker changes hands. Neither the raw files nor their stamps say whose they
are: the figures and the freshness of the former company went to the next one.
"""

from __future__ import annotations

import time

import duckdb
import pandas as pd

from crible.ingest.raw import RawInventory, write_raw_statement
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
    path = RawInventory.scan(tmp_path).files("esef", "ABN.AS")[("income", "annual")]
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
