"""What a former version of the parser read of the SEC does not outlive it.

The raw layer travels from one release to the next. The merge of a filing with the
history there fills what the filing does not have, and a cost that this version
refuses came back from the files of the last one: 89 % of gross margin."""

from __future__ import annotations

import time

import pandas as pd
import pytest

from crible.compute.snapshot import build_symbol_rows, latest_raw_frames
from crible.ingest.raw import write_raw_statement
from crible.ingest.service import run_edgar_bulk, run_edgar_cycle, run_fsds
from crible.providers.edgar import PARSER_REVISION, as_read_now

from tests.test_fr016_edgar import COMPANYFACTS, _bulk_zip
from tests.test_fsds import _fsds_zip, _us_universe, _ZipResp

GOOGLE = {"GOOGL": 1652044}


def _former(data_dir, provider: str, symbol: str = "GOOGL", year: str = "2024-12-31") -> None:
    """A company of 100 of sales, as the former parser wrote it: a part of its cost,
    and two of its loans."""
    statements = {
        "income": {"TotalRevenue": 100.0, "CostOfRevenue": 11.0, "NetIncome": 5.0},
        "balance": {"TotalAssets": 500.0, "LongTermDebt": 50.0, "CurrentDebt": 10.0},
    }
    for statement, figures in statements.items():
        write_raw_statement(
            data_dir,
            symbol=symbol,
            provider=provider,
            statement_type=statement,
            freq="annual",
            frame=pd.DataFrame([{"period": year, **figures}]),
            fetched_at=1000.0,
        )


def _income(data_dir, provider: str, symbol: str = "GOOGL") -> pd.DataFrame:
    return latest_raw_frames(data_dir, symbol, provider=provider)[("income", "annual")].set_index("period")


def test_a_cost_next_to_its_gross_profit_is_kept() -> None:
    """AAON: its revenue was not read, and is the sum of the two."""
    figures = {"period": "2025-12-31", "CostOfRevenue": 1056.4, "GrossProfit": 385.7}
    costless = {"period": "2024-12-31", "GrossProfit": 397.1}
    income = as_read_now({("income", "annual"): pd.DataFrame([figures, costless])})[("income", "annual")]
    assert income["CostOfRevenue"].dropna().tolist() == [1056.4]


class _Sec:
    """The quarterly archives, and which were asked for."""

    def __init__(self, down: tuple[str, ...] = (), **bodies: bytes) -> None:
        self.down, self.bodies, self.asked = down, bodies, []

    def stream(self, method, url, headers=None):
        name = url.rsplit("/", 1)[-1].removesuffix(".zip")
        self.asked.append(name)
        if name in self.down:
            raise RuntimeError("503")
        return _ZipResp(self.bodies.get(name) or _fsds_zip(["20201231"], cik="1"))


def test_the_figures_of_a_former_parser_are_only_those_this_one_reads(tmp_path) -> None:
    _former(tmp_path, "edgar")
    row = build_symbol_rows(tmp_path, ["GOOGL"]).iloc[-1]
    assert (row["revenue"], row["net_income"], row["long_term_debt"]) == (100.0, 5.0, 50.0)
    assert row[["cost_of_goods_sold", "gross_margin", "total_debt"]].isna().all()
    # a cost that the statement itself bears out is the whole one
    stated = pd.DataFrame(
        [{"period": "2024-12-31", "TotalRevenue": 100.0, "CostOfRevenue": 60.0, "GrossProfit": 40.0}]
    )
    key = ("income", "annual")
    assert as_read_now({key: stated})[key]["CostOfRevenue"].tolist() == [60.0]


def test_a_quarter_read_again_drops_what_the_former_parser_read(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["GOOGL"])
    _former(tmp_path, "edgar-fsds")
    http = _Sec(**{"2025q1": _fsds_zip(["20241231", "20231231"])})
    run_fsds([(2025, 1)], ticker_map=GOOGLE, http=http)
    # the annual reports of a whole year, the ones of the year before included
    assert http.asked == ["2025q1", "2024q4", "2024q3", "2024q2", "2024q1"]
    held = _income(tmp_path, "edgar-fsds")
    assert held["TotalRevenue"].to_dict() == {"2024-12-31": 100.0, "2023-12-31": 101.0}
    assert held["CostOfRevenue"].isna().all() and held["NetIncome"]["2024-12-31"] == 5.0
    assert (held["_parser_revision"] == PARSER_REVISION).all()
    assert pd.isna(build_symbol_rows(tmp_path, ["GOOGL"]).iloc[-1]["gross_margin"])
    # once: the next night reads the quarters it is asked for
    http.asked.clear()
    for archive in tmp_path.glob("mirror/edgar-fsds/*"):
        archive.unlink()
    run_fsds([(2025, 1)], ticker_map=GOOGLE, http=http)
    assert http.asked == ["2025q1"]


@pytest.mark.parametrize(("down", "settled"), [("2025q1", True), ("2024q2", False)])
def test_a_quarter_that_is_missing_leaves_the_former_files(tmp_path, monkeypatch, down, settled) -> None:
    """But the first one: it is published weeks after it closed, and until then the
    five archives would be read every night."""
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["GOOGL"])
    _former(tmp_path, "edgar-fsds")
    http = _Sec((down,), **{"2024q1": _fsds_zip(["20231231"], revenue0=90.0)})
    run_fsds([(2025, 1)], ticker_map=GOOGLE, http=http)
    held = _income(tmp_path, "edgar-fsds")
    assert ("_parser_revision" in held) == settled
    assert ("2023-12-31" in held.index) == settled


def test_the_bulk_archive_replaces_what_a_former_parser_read(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["AAPL", "GOOGL"])
    tickers = {"AAPL": 320193, **GOOGLE}
    _former(tmp_path, "edgar", "AAPL", "2024-09-28")
    _former(tmp_path, "edgar")  # out of the archive: nobody will read it again
    archive = _bulk_zip(tmp_path, {"CIK0000320193.json": COMPANYFACTS})
    run_edgar_bulk(zip_path=archive, ticker_map=tickers, download=False)
    assert "CostOfRevenue" not in _income(tmp_path, "edgar", "AAPL").dropna(axis=1, how="all")
    held = _income(tmp_path, "edgar")
    assert held["CostOfRevenue"].isna().all() and held["TotalRevenue"].tolist() == [100.0]
    files = sorted(tmp_path.glob("raw/provider=edgar/*/*.parquet"))
    run_edgar_bulk(zip_path=archive, ticker_map=tickers, download=False)
    assert sorted(tmp_path.glob("raw/provider=edgar/*/*.parquet")) == files


def test_a_sweep_cut_short_begins_with_the_former_files(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["AAPL", "GOOGL"])
    _former(tmp_path, "edgar")
    documents = {"CIK0000320193.json": COMPANYFACTS, "CIK0001652044.json": COMPANYFACTS}
    archive = _bulk_zip(tmp_path, documents)
    run_edgar_bulk(zip_path=archive, ticker_map={"AAPL": 320193, **GOOGLE}, download=False, limit=1)
    assert "_parser_revision" in _income(tmp_path, "edgar")
    assert not list(tmp_path.glob("raw/provider=edgar/symbol=AAPL/*"))


def test_the_cycle_reads_the_former_files_again_before_they_are_due(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["AAPL", "GOOGL"])
    _former(tmp_path, "edgar", "AAPL", "2024-09-28")
    _former(tmp_path, "edgar")
    yesterday = f"{int((time.time() - 86400) * 1000):015d}"
    for file in tmp_path.glob("raw/provider=edgar/*/*.parquet"):
        file.rename(file.with_name(file.name.replace("000000001000000", yesterday)))
    asked = []

    class Client:
        def companyfacts(self, cik):
            asked.append(cik)
            if cik == 320193:
                return COMPANYFACTS
            error = RuntimeError("404")
            error.response = type("R", (), {"status_code": 404})()
            raise error

    for _ in range(2):
        run_edgar_cycle(limit=5, client=Client(), ticker_map={"AAPL": 320193, **GOOGLE})
    assert sorted(asked) == [320193, 1652044]
    assert "_parser_revision" in _income(tmp_path, "edgar")
