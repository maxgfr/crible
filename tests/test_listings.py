"""One row per company: what makes two listings one company, which one is its
main, and the screens that keep only that one."""

from __future__ import annotations

import json

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from crible import mcp_server
from crible.api.main import create_app
from crible.cli import app
from crible.compute import listings
from crible.compute.listings import companies, main_listing, other_securities
from crible.compute.snapshot import finalize_snapshot, publish_snapshot


def _rows(*listings: dict) -> pd.DataFrame:
    """One row per listing: a priced share of Acme, unless told otherwise."""
    acme = {
        "period": "2025-12-31",
        "name": "Acme",
        "country": "FR",
        "net_income": 10.0,
        "total_assets": 100.0,
        "revenue": 50.0,
        "market_cap": 1000.0,
        "isin": None,
        "primary_listing": False,
        "depositary_receipt": False,
    }
    frame = pd.DataFrame([{**acme, **listing} for listing in listings])
    return frame.assign(company_group=frame["isin"].fillna("sym:" + frame["symbol"]))


def _mains(tmp_path, *listings: dict) -> list[str]:
    rows = _rows(*listings)
    return sorted(rows.loc[main_listing(rows, companies(rows), tmp_path), "symbol"].unique())


def test_the_same_filing_is_one_company_whatever_the_isin(tmp_path) -> None:
    """A receipt has its own ISIN, a line in Berlin has none."""
    assert _mains(
        tmp_path,
        {"symbol": "ACME.PA", "isin": "FR0000000001"},
        {"symbol": "ACMEY", "isin": "US0000000001", "depositary_receipt": True, "primary_listing": True},
        {"symbol": "ACM.BE"},
        {
            "symbol": "OTHER.PA",
            "isin": "FR0000000002",
            "net_income": 7.0,
            "total_assets": 70.0,
            "revenue": 1.0,
        },
    ) == ["ACME.PA", "OTHER.PA"]


def test_one_wrong_isin_does_not_merge_two_companies(tmp_path) -> None:
    """MTA.SG is Wärtsilä under the ISIN of ArcelorMittal: chained by ISIN,
    the 37 listings of both were one company."""
    other = {"net_income": 7.0, "total_assets": 70.0, "revenue": 5.0, "country": "LU", "name": "Mittal"}
    assert _mains(
        tmp_path,
        {"symbol": "ACME.PA", "isin": "FR0000000001"},
        {"symbol": "MIT.AS", "isin": "LU0000000001", **other},
        {"symbol": "ACM.SG", "isin": "LU0000000001"},
    ) == ["ACME.PA", "MIT.AS"]


def test_a_line_with_the_years_of_two_companies_does_not_chain_them(tmp_path) -> None:
    """BTL.SG has the figures of Baxter until 2025 and those of BT after: it
    hid BT, with its 12 listings, behind Baxter."""
    baxter = {"net_income": 7.0, "total_assets": 70.0, "revenue": 5.0, "period": "2024-12-31"}
    old = [{"symbol": s, "name": "Baxter", "country": "US", **baxter} for s in ("BAX", "BTL.F", "BTL.MU")]
    bt = [{"symbol": s, "country": "GB"} for s in ("BT-A.L", "BTQ.F", "BTQ.MU")]
    mixed = [{"symbol": "BTL.SG", **baxter}, {"symbol": "BTL.SG"}]
    assert _mains(tmp_path, *old, *bt, *mixed) == ["BAX", "BT-A.L"]


def test_the_mixed_line_does_not_chain_them_by_its_older_years_either(tmp_path) -> None:
    """The same line with a year of its own on top: alone at first, it agreed
    with both companies at once."""
    baxter = {"net_income": 7.0, "total_assets": 70.0, "revenue": 5.0, "period": "2024-12-31"}
    old = [{"symbol": s, "name": "Baxter", "country": "US", **baxter} for s in ("BAX", "BTL.F", "BTL.MU")]
    bt = [{"symbol": s, "country": "GB"} for s in ("BT-A.L", "BTQ.F", "BTQ.MU")]
    own = {"net_income": 8.0, "total_assets": 90.0, "revenue": 6.0, "period": "2026-12-31"}
    mixed = [{"symbol": "BTL.SG", **baxter}, {"symbol": "BTL.SG"}, {"symbol": "BTL.SG", **own}]
    assert _mains(tmp_path, *old, *bt, *mixed) == ["BAX", "BT-A.L"]
    assert _mains(tmp_path, *mixed, *bt, *old) == ["BAX", "BT-A.L"]
    # one line against one is no majority: BT is shown even if it is twice
    assert "BT-A.L" in _mains(tmp_path, *old, bt[0], *mixed)


def test_the_lines_of_one_company_under_two_names_stay_together(tmp_path) -> None:
    """Shell's OTC line has the profit before minority interests, and shares
    its ISIN with one line out of two: all have the same total assets."""
    before = {"net_income": 11.0, "isin": "GB0000000001"}
    assert _mains(
        tmp_path,
        {"symbol": "SHEL.L", "country": "GB"},
        {"symbol": "SHEL", "country": "GB", "name": "Shell"},
        {"symbol": "RYDAF", "country": "GB", "name": "Shell", **before},
        {"symbol": "RYD.F", "country": "GB", "name": "Royal Dutch", **before},
    ) == ["SHEL.L"]


def test_a_holding_that_once_filed_the_same_figures_is_shown(tmp_path) -> None:
    """Heineken Holding files what Heineken files, but for a year or two."""
    names = {"HEIA.AS": "Heineken", "HNK1.F": "Heineken", "HEIO.AS": "Holding", "4H5.F": "Holding"}
    now = {"Heineken": {}, "Holding": {"net_income": 5.0, "total_assets": 99.0}}
    lines = [
        {"symbol": s, "name": name, "country": "NL", **figures}
        for s, name in names.items()
        for figures in ({"period": "2022-12-31"}, now[name])
    ]
    assert _mains(tmp_path, *lines) == ["HEIA.AS", "HEIO.AS"]
    # a restated balance sheet is no other company
    assert _mains(tmp_path, *[{**line, "name": "Heineken"} for line in lines]) == ["HEIA.AS"]


def test_figures_that_say_nothing_do_not_make_a_company(tmp_path) -> None:
    shell = {"net_income": 0.0, "total_assets": 0.0, "revenue": 0.0, "market_cap": None}
    lines = [{"symbol": s, "name": s, **shell} for s in ("A.PA", "B.PA")]
    assert _mains(tmp_path, *lines) == ["A.PA", "B.PA"]
    # nor do the total assets alone: they need the ISIN or the name
    lines = [
        {"symbol": s, "name": s, "net_income": n, "revenue": None} for s, n in (("A.PA", 1.0), ("B.PA", 2.0))
    ]
    assert _mains(tmp_path, *lines) == ["A.PA", "B.PA"]
    assert _mains(tmp_path, *({**line, "name": "Acme"} for line in lines)) == ["A.PA"]


def test_a_listing_without_a_filing_follows_its_isin(tmp_path) -> None:
    nothing = {"net_income": None, "total_assets": None, "revenue": None, "market_cap": None}
    assert _mains(
        tmp_path,
        {"symbol": "ACM.F", "isin": "FR0000000001", **nothing},
        {"symbol": "ACME.PA", "isin": "FR0000000001"},
        {"symbol": "ALONE.PA", "isin": "FR0000000009", **nothing},
    ) == ["ACME.PA", "ALONE.PA"]


@pytest.mark.parametrize(
    ("better", "worse"),
    [
        # each line alone decides, whatever the ones below it say
        ({"symbol": "ACM.F"}, {"symbol": "ACME.PA", "market_cap": None}),
        ({"symbol": "ACM.F"}, {"symbol": "ACME.PA", "depositary_receipt": True}),
        ({"symbol": "ACME.PA"}, {"symbol": "ACM.F", "primary_listing": True}),
        (
            {"symbol": "ACM.AS", "isin": "NL0000000001"},
            {"symbol": "ACM", "isin": "NL0000000001", "primary_listing": True},
        ),
        ({"symbol": "ACMEX.F", "primary_listing": True}, {"symbol": "ACM.MU"}),
        ({"symbol": "ACMEX.F"}, {"symbol": "ACM.MU"}),  # it trades more
        ({"symbol": "ACM.DU"}, {"symbol": "ACMEX.DU"}),
        ({"symbol": "ACM.DU"}, {"symbol": "ACM.HA"}),
    ],
)
def test_the_main_listing_in_order(tmp_path, better, worse) -> None:
    (tmp_path / "caps").mkdir()
    pd.DataFrame(
        [("ACMEX.F", 10.0, 1000.0, "EUR"), ("ACM.MU", 10.0, 10.0, "EUR")],
        columns=["symbol", "close", "volume", "currency"],
    ).to_parquet(tmp_path / "caps" / "tradingview.parquet")
    assert _mains(tmp_path, better, worse) == [better["symbol"]]
    assert _mains(tmp_path, worse, better) == [better["symbol"]]


def test_the_snapshot_says_which_listing_is_the_main_one(tmp_path) -> None:
    pd.DataFrame(
        {
            "symbol": ["ACME.PA", "ACM.F"],
            "name": "Acme",
            "country": "FR",
            "region": "europe",
            "sector": "Industrials",
            "currency": "EUR",
            "isin": "FR0000000001",
            "company_group": "FR0000000001",
        }
    ).to_parquet(tmp_path / "universe.parquet")
    keep = ["symbol", "period", "net_income", "total_assets", "revenue", "market_cap"]
    years = [{"symbol": s, "period": p} for s in ("ACME.PA", "ACM.F") for p in ("2024-12-31", "2025-12-31")]
    snapshot = finalize_snapshot(_rows(*years)[keep], tmp_path)
    # every year of the listing, so that its history can be filtered too
    assert snapshot.groupby("symbol")["main_listing"].agg(list).to_dict() == {
        "ACME.PA": [True, True],
        "ACM.F": [False, False],
    }


@pytest.fixture()
def screened(tmp_path, monkeypatch):
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    rows = _rows({"symbol": "ACME.PA"}, {"symbol": "ACM.F"}, {"symbol": "ACMEY"}).assign(piotroski_f=8)
    publish_snapshot(rows.assign(main_listing=rows["symbol"] == "ACME.PA"), tmp_path)
    return tmp_path


def _cli(*arguments: str) -> dict:
    result = CliRunner().invoke(app, ["screen", *arguments, "--format", "json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_every_reader_has_all_listings_unless_asked(screened) -> None:
    client = TestClient(create_app())
    # an OR must not let the other listings back in
    query = "piotroski_f >= 7 OR country = 'FR'"

    def api(**listings) -> int:
        return client.post("/api/screen", json={"query": query, **listings}).json()["total"]

    def csv(**listings) -> int:
        answer = client.get("/api/screen.csv", params={"query": query, **listings})
        return len(answer.text.splitlines()) - 1

    assert (api(), api(listings="all"), api(listings="main")) == (3, 3, 1)
    kinds = {f["name"]: f["type"] for f in client.get("/api/fields").json()}
    assert (kinds["main_listing"], kinds["piotroski_f"], kinds["name"]) == ("boolean", "number", "string")
    assert (csv(), csv(listings="main")) == (3, 1)
    assert client.post("/api/screen", json={"query": query, "listings": "main"}).json()["listings"] == "main"
    assert client.post("/api/screen", json={"query": query, "listings": "x"}).status_code == 422
    assert _cli(query)["total"] == 3
    assert [r["symbol"] for r in _cli(query, "--listings", "main")["rows"]] == ["ACME.PA"]
    assert _cli(query, "--listings", "main", "--limit", "0")["total"] == 1
    assert mcp_server.screen(query)["total"] == 3
    assert mcp_server.screen(query, listings="main")["total"] == 1
    out = screened / "out.csv"
    CliRunner().invoke(app, ["export", query, "--out", str(out), "--listings", "main"])
    assert pd.read_csv(out)["symbol"].tolist() == ["ACME.PA"]


def test_a_dataset_without_the_column(tmp_path, monkeypatch) -> None:
    """The interface cannot know before it asks; a command can be told."""
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    publish_snapshot(_rows({"symbol": "ACME.PA"}, {"symbol": "ACM.F"}), tmp_path)
    client = TestClient(create_app())
    answer = client.post("/api/screen", json={"query": "", "listings": "main"}).json()
    # the interface makes its link from what was really applied
    assert (answer["total"], answer["listings"]) == (2, "all")
    result = CliRunner().invoke(app, ["screen", "--listings", "main"])
    assert result.exit_code == 1 and "main one" in result.output
    assert CliRunner().invoke(app, ["screen", "--listings", "home"]).exit_code == 1


def _others(tmp_path, *listings: dict) -> list[str]:
    rows = _rows(*listings)
    return sorted(other_securities(rows, companies(rows), tmp_path))


def test_a_price_that_is_not_one_of_a_share_gives_no_market_value(tmp_path) -> None:
    """Robertet: 837 euros a share, 630 a certificate without the vote, and 81
    the voting right alone, whose P/E was 1.6."""
    robertet = [
        {"symbol": "RBT.PA", "isin": "FR0000039091", "market_cap": 1754.0},
        {"symbol": "CBE.PA", "isin": "FR0000045601", "market_cap": 1320.0},
        {"symbol": "CBR.PA", "isin": "FR0000045619", "market_cap": 170.0},
    ]
    assert _others(tmp_path, *robertet) == ["CBR.PA"]
    rows = finalize_snapshot(
        _rows(*robertet)
        .drop(columns=["isin", "company_group", "name", "country", "primary_listing"])
        .assign(price_to_earnings_ratio=5.0, net_margin=0.1, return_6m=0.2),
        _universe_of(tmp_path, robertet),
    ).set_index("symbol")
    assert rows.loc["CBR.PA", ["market_cap", "price_to_earnings_ratio"]].isna().all()
    assert rows.loc["CBR.PA", ["net_margin", "return_6m"]].tolist() == [0.1, 0.2]
    assert rows.loc["CBE.PA", "price_to_earnings_ratio"] == 5.0
    # amounts in two currencies are not set side by side
    in_kronor = [robertet[0] | {"reporting_currency": "EUR"}, robertet[2] | {"reporting_currency": "SEK"}]
    assert _others(tmp_path, *in_kronor) == []


def _universe_of(tmp_path, listings: list[dict]):
    pd.DataFrame(listings).assign(name="Robertet SA", country="FR", primary_listing=False).assign(
        company_group=lambda frame: frame["isin"]
    ).drop(columns="market_cap").to_parquet(tmp_path / "universe.parquet")
    return tmp_path


def test_the_odd_line_of_an_isin_is_not_the_main_one(tmp_path) -> None:
    """Diageo's receipt of four shares, quoted in London under the share's own
    ISIN, was the main listing, at four times the company."""
    lines = [
        {"symbol": symbol, "country": "GB", "isin": "GB0002374006", "market_cap": cap}
        for symbol, cap in (("DGED.L", 4200.0), ("DGE.L", 1000.0), ("GUI.F", 990.0), ("GUI.DE", 995.0))
    ]
    assert _others(tmp_path, *lines) == ["DGED.L"]
    # two old prices in Germany do not outvote the one of the census
    census = pd.DataFrame({"symbol": ["DGED.L"], "volume": [1.0], "close": [1.0], "currency": ["EUR"]})
    (tmp_path / "caps").mkdir()
    census.to_parquet(tmp_path / "caps" / "tradingview.parquet")
    assert _others(tmp_path, *lines) == ["DGE.L", "GUI.DE", "GUI.F"]


def test_the_companies_are_told_apart_once(tmp_path, monkeypatch) -> None:
    """Half the time of the stage every night runs again over all the rows."""
    calls = []
    monkeypatch.setattr(listings, "companies", lambda rows: calls.append(1) or companies(rows))
    lines = [
        {"symbol": symbol, "isin": "FR0000039091", "market_cap": 1754.0} for symbol in ("RBT.PA", "RBT.F")
    ]
    rows = _rows(*lines).drop(columns=["isin", "company_group", "name", "country", "primary_listing"])
    assert finalize_snapshot(rows, _universe_of(tmp_path, lines))["main_listing"].tolist() == [True, False]
    assert calls == [1]


def test_a_fraction_of_a_share_is_never_the_main_listing(tmp_path) -> None:
    """Nestlé's Canadian receipt has a broken filing (105 billion of profit), so
    it joins no company: it was shown as one, next to Nestlé."""
    broken = {"net_income": 105.0, "total_assets": 846.0, "revenue": 1207.0, "market_cap": None}
    assert _mains(
        tmp_path,
        {"symbol": "ACME.PA"},
        {"symbol": "ACME.TO", "name": "Acme CDR (CAD Hedged)", "isin": "CA0000000001", **broken},
        {"symbol": "ACME34.SA", "name": "ACME DRN", "net_income": 3.0, "total_assets": 7.0, "revenue": 5.0},
    ) == ["ACME.PA"]


def test_the_australian_isin_of_a_foreign_company_is_not_its_home(tmp_path) -> None:
    """Sydney gives its line on a foreign share an ISIN of its own: Glencore's
    main listing is London, where it trades, not GLC.AX."""
    (tmp_path / "caps").mkdir()
    pd.DataFrame(
        [("ACM.AX", 10.0, 10.0, "EUR"), ("ACME.L", 10.0, 1000.0, "EUR")],
        columns=["symbol", "close", "volume", "currency"],
    ).to_parquet(tmp_path / "caps" / "tradingview.parquet")
    sydney = {"symbol": "ACM.AX", "isin": "AU0000000001", "primary_listing": True}
    london = {"symbol": "ACME.L", "isin": "JE0000000001", "primary_listing": True}
    assert _mains(tmp_path, {**sydney, "country": "CH"}, {**london, "country": "CH"}) == ["ACME.L"]
    assert _mains(tmp_path, {**sydney, "country": "AU"}, {**london, "country": "AU"}) == ["ACM.AX"]


def test_london_trades_in_pence(tmp_path) -> None:
    """The census quotes London in GBX, which has no rate: every line there
    counted as one that does not trade, and Glencore's was Sydney."""
    from crible.providers.fx import _mirror_file

    (tmp_path / "caps").mkdir()
    pd.DataFrame(
        [("GLC.AX", 9.65, 670_706.0, "AUD"), ("GLEN.L", 483.1, 6_318_373.0, "GBX")],
        columns=["symbol", "close", "volume", "currency"],
    ).to_parquet(tmp_path / "caps" / "tradingview.parquet")
    rates = _mirror_file(tmp_path)
    rates.parent.mkdir(parents=True, exist_ok=True)
    rates.write_text('{"rates": {"AUD": 1.76, "GBP": 0.87}}')
    turnover = listings._turnover(tmp_path)
    assert turnover["GLEN.L"] == pytest.approx(6_318_373 * 4.831 / 0.87)
    glencore = {"country": "CH", "primary_listing": True}
    assert _mains(
        tmp_path,
        {"symbol": "GLC.AX", "isin": "AU0000489395", **glencore},
        {"symbol": "GLEN.L", "isin": "JE00B4T3BW64", **glencore},
    ) == ["GLEN.L"]
