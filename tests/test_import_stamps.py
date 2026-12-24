"""The stamp of a raw frame is the moment it was WRITTEN. An import gave the
moment it began writing to every listing: a compute that starts while it runs
takes its own start as the watermark, and every listing written after that
moment carried an older stamp, so no later compute rebuilt it."""

from __future__ import annotations

import io
import itertools
import time
import zipfile
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from crible.ingest.defeatbeta import import_defeatbeta_fundamentals
from crible.ingest.enrichment import run_companies_house, run_cvm, run_fsds, run_twse
from crible.ingest.mirror import fetch_if_stale  # noqa: F401 — its `now` default is read at import
from crible.ingest.raw import RawInventory
from crible.ingest.service import run_edgar_bulk
from crible.universe import bootstrap_universe


@pytest.fixture
def ticking(monkeypatch):
    """A clock that moves on one second each time it is read."""
    ticks = itertools.count(1_790_000_000)
    monkeypatch.setattr(time, "time", lambda: float(next(ticks)))


def _stamps(data_dir: Path, *symbols: str) -> list[float]:
    inventory = RawInventory.scan(data_dir)
    return [inventory.newest_stamp(symbol) for symbol in symbols]


def test_edgar_bulk_stamps_each_listing_when_it_is_written(tmp_path, monkeypatch, ticking) -> None:
    from tests.test_fr016_edgar import COMPANYFACTS, _bulk_zip
    from tests.test_fsds import _us_universe

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["GOOG", "GOOGL"])
    run_edgar_bulk(
        zip_path=_bulk_zip(tmp_path, {"CIK0001652044.json": COMPANYFACTS}),
        ticker_map={"GOOG": 1652044, "GOOGL": 1652044},
        download=False,
    )
    assert len(set(_stamps(tmp_path, "GOOG", "GOOGL"))) == 2


def test_fsds_stamps_each_listing_when_it_is_written(tmp_path, monkeypatch, ticking) -> None:
    from tests.test_fsds import _fsds_zip, _QuarterHttp, _us_universe

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["GOOG", "GOOGL"])
    run_fsds(
        [(2024, 1)],
        ticker_map={"GOOG": 1652044, "GOOGL": 1652044},
        http=_QuarterHttp({"2024q1": _fsds_zip(["20231231"])}),
    )
    assert len(set(_stamps(tmp_path, "GOOG", "GOOGL"))) == 2


def test_cvm_stamps_each_listing_when_it_is_written(tmp_path, monkeypatch, ticking) -> None:
    import crible.providers.cvm as cvm
    from tests.test_cvm import CNPJ_BB, CNPJ_IND, _dfp_zip, _fca_zip, _MultiHttp, _seed_br_universe

    _seed_br_universe(tmp_path, monkeypatch)
    monkeypatch.setattr(
        cvm, "resolve_cvm", lambda symbols, path: ({"BBAS3.SA": CNPJ_BB, "INDL4.SA": CNPJ_IND}, [])
    )
    year = time.gmtime(time.time()).tm_year
    outcome = run_cvm(
        years=5,
        limit=10,
        http=_MultiHttp(
            {
                "fca_cia_aberta": _fca_zip().getvalue(),
                f"dfp_cia_aberta_{year}": _dfp_zip(year).getvalue(),
            }
        ),
    )
    assert outcome["written"] == 2
    assert len(set(_stamps(tmp_path, "BBAS3.SA", "INDL4.SA"))) == 2


def test_twse_stamps_each_listing_when_it_is_written(tmp_path, monkeypatch, ticking) -> None:
    from tests.test_twse import _balance_row, _income_row, _JsonHttp

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    con = duckdb.connect(str(tmp_path / "crible.duckdb"))
    bootstrap_universe(
        con,
        pd.DataFrame(
            {
                "symbol": ["2317.TW", "2330.TW"],
                "name": ["a", "b"],
                "country": "Taiwan",
                "sector": "IT",
                "industry": "Semi",
                "exchange": "TAI",
                "currency": "TWD",
            }
        ),
    )
    con.close()
    outcome = run_twse(
        limit=10,
        http=_JsonHttp(
            {
                "t187ap06": [_income_row(code="2317"), _income_row(code="2330")],
                "t187ap07": [
                    _balance_row(code="2317", year="114", quarter="4"),
                    _balance_row(code="2330", year="114", quarter="4"),
                ],
            }
        ),
    )
    assert outcome["written"] == 2
    assert len(set(_stamps(tmp_path, "2317.TW", "2330.TW"))) == 2


def test_companies_house_stamps_each_listing_when_it_is_written(tmp_path, monkeypatch, ticking) -> None:
    from tests.test_companies_house import IXBRL, _ZipHttp

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("Prod223_0081_01234567_20231231.html", IXBRL)
        archive.writestr("Prod223_0081_07654321_20231231.html", IXBRL)
    run_companies_house(
        {"AAA.L": "01234567", "BBB.L": "07654321"},
        url="https://x/accounts.zip",
        http=_ZipHttp(buf.getvalue()),
    )
    assert len(set(_stamps(tmp_path, "AAA.L", "BBB.L"))) == 2


def test_defeatbeta_stamps_each_listing_when_it_is_written(tmp_path, ticking) -> None:
    from tests.test_defeatbeta import _statements_table

    pd.DataFrame({"symbol": ["AAA", "BBB"]}).to_parquet(tmp_path / "universe.parquet", index=False)
    import_defeatbeta_fundamentals(tmp_path, table=_statements_table(tmp_path, symbols=("AAA", "BBB")))
    assert len(set(_stamps(tmp_path, "AAA", "BBB"))) == 2
