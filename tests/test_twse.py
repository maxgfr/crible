"""Audited Taiwan — TWSE OpenAPI. Pinned rules: ROC year +1911, TWD
thousands ×1000, cumulative-YTD income → Q4-only annual, Q1-Q3 balances go
quarterly, and the raw layer IS the forward-accumulation store."""

from __future__ import annotations

import json

import duckdb
import pandas as pd

from crible.providers.twse import frames_from_reports, roc_period


def _income_row(code="2330", year="114", quarter="4", revenue="1000", net="200"):
    return {
        "出表日期": "1150717",
        "年度": year,
        "季別": quarter,
        "公司代號": code,
        "公司名稱": "X",
        "營業收入": revenue,
        "營業成本": "600",
        "營業毛利（毛損）淨額": "400",
        "營業費用": "100",
        "營業利益（損失）": "300",
        "稅前淨利（淨損）": "250",
        "所得稅費用（利益）": "50",
        "本期淨利（淨損）": net,
        "繼續營業單位本期淨利（淨損）": "999",
    }


def _balance_row(code="2330", year="115", quarter="1", assets="5000"):
    return {
        "出表日期": "1150717",
        "年度": year,
        "季別": quarter,
        "公司代號": code,
        "公司名稱": "X",
        "流動資產": "2000",
        "資產總額": assets,
        "流動負債": "800",
        "負債總額": "1500",
        "保留盈餘": "900",
        "歸屬於母公司業主之權益合計": "3300",
        "權益總額": "3500",
    }


def test_roc_period_conversion() -> None:
    assert roc_period("114", "4") == "2025-12-31"
    assert roc_period("115", "1") == "2026-03-31"
    assert roc_period("garbage", "1") is None and roc_period("115", "9") is None


def test_frames_pin_the_ground_rules() -> None:
    income = [_income_row(quarter="4"), _income_row(quarter="2", year="115")]  # Q2 dropped
    balance = [_balance_row(quarter="1", year="115"), _balance_row(quarter="4", year="114")]
    frames = frames_from_reports(income, balance, "2330")

    annual = frames[("income", "annual")].set_index("period")
    assert list(annual.index) == ["2025-12-31"]  # cumulative YTD: only Q4 is the year
    assert annual.loc["2025-12-31", "TotalRevenue"] == 1_000_000.0  # thousands ×1000
    assert annual.loc["2025-12-31", "NetIncome"] == 200_000.0  # rank 0 beats the fallback

    annual_balance = frames[("balance", "annual")].set_index("period")
    assert annual_balance.loc["2025-12-31", "StockholdersEquity"] == 3_300_000.0  # parent equity wins
    quarterly = frames[("balance", "quarterly")].set_index("period")
    assert list(quarterly.index) == ["2026-03-31"]  # Q1 instant stays OUT of annual

    assert frames_from_reports(income, balance, "9999") == {}


def test_net_income_is_the_parents_share_as_equity_is() -> None:
    """Far Eastern New Century (1402), third quarter of 2026: 7.6 of its 16.6
    billion belong to other shareholders. Read here as a fourth quarter."""
    row = _income_row(code="1402", net="16645058.00")
    row["淨利（淨損）歸屬於母公司業主"] = "9014600.00"
    row["淨利（淨損）歸屬於非控制權益"] = "7630458.00"
    annual = frames_from_reports([row], [], "1402")[("income", "annual")]
    assert annual.iloc[-1]["NetIncome"] == 9_014_600e3

    row["淨利（淨損）歸屬於母公司業主"] = ""  # no minority: the split is left blank
    annual = frames_from_reports([row], [], "1402")[("income", "annual")]
    assert annual.iloc[-1]["NetIncome"] == 16_645_058e3


class _JsonHttp:
    def __init__(self, by_url: dict[str, list]) -> None:
        self.by_url = by_url

    def stream(self, method, url, headers=None):
        for fragment, rows in self.by_url.items():
            if fragment in url:
                return _Resp(json.dumps(rows).encode("utf-8"))
        return _Resp(b"[]")


class _Resp:
    def __init__(self, body: bytes) -> None:
        self.status_code = 200
        self._body = body
        self.headers = {}

    def raise_for_status(self):
        pass

    def iter_bytes(self, chunk_size: int = 0):
        yield self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _seed_tw_universe(tmp_path, monkeypatch) -> None:
    from crible.universe import bootstrap_universe

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    con = duckdb.connect(str(tmp_path / "crible.duckdb"))
    bootstrap_universe(
        con,
        pd.DataFrame(
            [
                {
                    "symbol": "2330.TW",
                    "name": "TSMC",
                    "country": "Taiwan",
                    "sector": "IT",
                    "industry": "Semi",
                    "exchange": "TAI",
                    "currency": "TWD",
                    "market_cap": "Mega Cap",
                    "isin": None,
                },
            ]
        ),
    )
    con.close()


def test_run_twse_accumulates_forward_in_the_raw_layer(tmp_path, monkeypatch) -> None:
    """Snapshot endpoints forget history: run 1 writes FY2025; run 2 (the
    next year's snapshot) must hold BOTH periods in one frame."""
    from crible.ingest.enrichment import run_twse

    _seed_tw_universe(tmp_path, monkeypatch)
    first = _JsonHttp(
        {"t187ap06": [_income_row(year="114")], "t187ap07": [_balance_row(year="114", quarter="4")]}
    )
    outcome = run_twse(limit=10, http=first)
    assert outcome["enriched"] == 1

    # a year later: the endpoint now serves FY2026 only — mirror must refetch
    import shutil

    shutil.rmtree(tmp_path / "mirror" / "twse")
    second = _JsonHttp(
        {
            "t187ap06": [_income_row(year="115", revenue="2000")],
            "t187ap07": [_balance_row(year="115", quarter="4")],
        }
    )
    outcome = run_twse(limit=10, http=second)
    assert outcome["enriched"] == 1

    files = sorted(tmp_path.glob("raw/provider=twse/symbol=2330.TW/income-annual-*.parquet"))
    income = pd.read_parquet(files[-1]).set_index("period")
    assert {"2025-12-31", "2026-12-31"} <= set(income.index)  # history accumulated
    assert income.loc["2026-12-31", "TotalRevenue"] == 2_000_000.0


def test_run_twse_limit_zero_is_a_pure_noop(tmp_path, monkeypatch) -> None:
    from crible.ingest.enrichment import run_twse

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    assert run_twse(limit=0)["skipped"] == "limit 0"
    assert not (tmp_path / "mirror").exists()


def test_run_twse_limit_counts_real_writes_only(tmp_path, monkeypatch) -> None:
    """limit=1 over two codes: the unchanged first code must not eat the
    limit forever — the second run reaches the second code."""
    from crible.ingest.enrichment import run_twse
    from crible.universe import bootstrap_universe

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    con = duckdb.connect(str(tmp_path / "crible.duckdb"))
    rows = [
        {
            "symbol": f"{code}.TW",
            "name": code,
            "country": "Taiwan",
            "sector": "IT",
            "industry": "Semi",
            "exchange": "TAI",
            "currency": "TWD",
            "market_cap": "Mega Cap",
            "isin": None,
        }
        for code in ("2317", "2330")
    ]
    bootstrap_universe(con, pd.DataFrame(rows))
    con.close()
    http = _JsonHttp(
        {
            "t187ap06": [_income_row(code="2317"), _income_row(code="2330")],
            "t187ap07": [
                _balance_row(code="2317", year="114", quarter="4"),
                _balance_row(code="2330", year="114", quarter="4"),
            ],
        }
    )
    run_twse(limit=1, http=http)
    run_twse(limit=1, http=http)
    assert list(tmp_path.glob("raw/provider=twse/symbol=2317.TW/*.parquet"))
    assert list(tmp_path.glob("raw/provider=twse/symbol=2330.TW/*.parquet"))


def test_the_totals_are_read_under_both_spellings() -> None:
    """The feed of December 2026 (ACE Plastics, 1342) says 總計 where the code
    knew 總額: no total was read, and a company without a minority, whose
    parent's equity is left blank, had no equity at all."""
    row = {
        "出表日期": "1151222",
        "年度": "115",
        "季別": "3",
        "公司代號": "1342",
        "資產總計": "3929831.00",
        "負債總計": "1499857.00",
        "歸屬於母公司業主之權益合計": "",
        "權益總計": "2429974.00",
    }
    balance = frames_from_reports([], [row], "1342")[("balance", "quarterly")].iloc[0]
    assert balance["TotalAssets"] == 3_929_831_000.0
    assert balance["TotalLiabilitiesNetMinorityInterest"] == 1_499_857_000.0
    assert balance["StockholdersEquity"] == 2_429_974_000.0


def test_a_maintenance_message_does_not_replace_the_reports(tmp_path, monkeypatch) -> None:
    """HTTP 200 with {"error": "maintenance"} replaced the last reports and
    was fresh for a day: the run said nothing of it and enriched nobody."""
    from crible.ingest.enrichment import run_twse

    _seed_tw_universe(tmp_path, monkeypatch)
    down = _JsonHttp({"t187ap06": {"error": "maintenance"}, "t187ap07": {"error": "maintenance"}})
    outcome = run_twse(limit=10, http=down)
    assert "not the data asked for" in outcome["outage"] and outcome["enriched"] == 0
    assert not list((tmp_path / "mirror" / "twse").iterdir())

    good = {"t187ap06": [_income_row(year="114")], "t187ap07": [_balance_row(year="114", quarter="4")]}
    assert run_twse(limit=10, http=_JsonHttp(good))["enriched"] == 1
    for meta in (tmp_path / "mirror" / "twse").glob("*.meta.json"):
        meta.write_text("{}")  # stale
    outcome = run_twse(limit=10, http=down)
    assert outcome["enriched"] == 1 and outcome["outage"] is None


def test_a_numeric_zero_is_a_figure() -> None:
    row = _income_row(net=50)
    row["淨利（淨損）歸屬於母公司業主"] = 0
    assert frames_from_reports([row], [], "2330")[("income", "annual")].iloc[-1]["NetIncome"] == 0.0
    row["淨利（淨損）歸屬於母公司業主"] = None
    assert frames_from_reports([row], [], "2330")[("income", "annual")].iloc[-1]["NetIncome"] == 50_000.0
