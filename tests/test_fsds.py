"""FR-017 — SEC Financial Statement Data Sets (FSDS) — deep 'as-filed' US history.

The quarterly FSDS ZIPs (sub.txt + num.txt, tab-separated) carry the flat
'as filed' numbers going back to 2009 — the historical depth companyfacts
(capped at 8 fiscal years) lacks. Public domain → fully redistributable. This
provider maps the us-gaap tags with EDGAR's own CONCEPT_MAP and keeps only
full-year durations (qtrs=4) / instants (qtrs=0), the F9 guard.
"""

from __future__ import annotations

import io
import zipfile

import pandas as pd
import pytest

from crible.providers.edgar_fsds import frames_from_fsds, iter_fsds


def _tsv(rows: list[list[str]]) -> str:
    return "\n".join("\t".join(r) for r in rows) + "\n"


SUB = _tsv(
    [
        ["adsh", "cik", "name", "form", "period", "fy", "fp"],
        ["0000320193-24-000001", "320193", "APPLE INC", "10-K", "20240930", "2024", "FY"],
        ["0000000000-24-000009", "999999", "OTHER CO", "10-K", "20240930", "2024", "FY"],
    ]
)

NUM = _tsv(
    [
        ["adsh", "tag", "version", "coreg", "ddate", "qtrs", "uom", "value", "footnote"],
        ["0000320193-24-000001", "Revenues", "us-gaap/2024", "", "20240930", "4", "USD", "391035000000", ""],
        ["0000320193-24-000001", "Revenues", "us-gaap/2024", "", "20230930", "4", "USD", "383285000000", ""],
        [
            "0000320193-24-000001",
            "Revenues",
            "us-gaap/2024",
            "",
            "20240630",
            "1",
            "USD",
            "85777000000",
            "",
        ],  # Q3 interim — dropped
        [
            "0000320193-24-000001",
            "NetIncomeLoss",
            "us-gaap/2024",
            "",
            "20240930",
            "4",
            "USD",
            "93736000000",
            "",
        ],
        ["0000320193-24-000001", "Assets", "us-gaap/2024", "", "20240930", "0", "USD", "364980000000", ""],
        [
            "0000320193-24-000001",
            "AssetsCurrent",
            "us-gaap/2024",
            "",
            "20240930",
            "0",
            "USD",
            "152987000000",
            "",
        ],
        ["0000000000-24-000009", "Revenues", "us-gaap/2024", "", "20240930", "4", "USD", "123.0", ""],
    ]
)


def test_frames_from_fsds_maps_full_year_facts_and_drops_interims() -> None:
    frames = frames_from_fsds(SUB, NUM, {320193})
    income = frames[320193][("income", "annual")].set_index("period")
    assert income.loc["2024-09-30", "TotalRevenue"] == 391035000000.0
    assert income.loc["2023-09-30", "TotalRevenue"] == 383285000000.0  # deep history
    assert income.loc["2024-09-30", "NetIncome"] == 93736000000.0
    # the qtrs=1 interim revenue never becomes an annual fact
    assert "2024-06-30" not in income.index
    balance = frames[320193][("balance", "annual")].set_index("period")
    assert balance.loc["2024-09-30", "TotalAssets"] == 364980000000.0
    assert balance.loc["2024-09-30", "CurrentAssets"] == 152987000000.0
    # a CIK outside the wanted set is never emitted
    assert 999999 not in frames


def test_frames_from_fsds_drops_segmented_rows() -> None:
    """Real FSDS num.txt carries a `segments` column; only whole-entity facts
    (segments empty) are the consolidated total. A segmented row (by geography /
    business) must NEVER be booked as the total — caught by real-data validation
    where GOOGL revenue came out $56.8B (AsiaPacific) instead of $350B. The
    segmented row is listed first to defeat first-writer-wins."""
    sub = _tsv(
        [
            ["adsh", "cik", "name", "form", "period", "fy", "fp"],
            ["A1", "1652044", "ALPHABET", "10-K", "20241231", "2024", "FY"],
        ]
    )
    num = _tsv(
        [
            ["adsh", "tag", "version", "ddate", "qtrs", "uom", "segments", "coreg", "value", "footnote"],
            [
                "A1",
                "RevenueFromContractWithCustomerExcludingAssessedTax",
                "us-gaap/2024",
                "20241231",
                "4",
                "USD",
                "Geographical=AsiaPacific;",
                "",
                "56815000000",
                "",
            ],
            [
                "A1",
                "RevenueFromContractWithCustomerExcludingAssessedTax",
                "us-gaap/2024",
                "20241231",
                "4",
                "USD",
                "",
                "",
                "350018000000",
                "",
            ],
        ]
    )
    income = frames_from_fsds(sub, num, {1652044})[1652044][("income", "annual")].set_index("period")
    assert income.loc["2024-12-31", "TotalRevenue"] == 350018000000.0  # consolidated, not a segment


def test_frames_from_fsds_drops_co_registrant_rows() -> None:
    """F10 — a co-registrant (coreg non-empty) value must never be booked as the
    consolidated figure; the coreg row is listed first to defeat first-writer-wins."""
    sub = _tsv(
        [
            ["adsh", "cik", "name", "form", "period", "fy", "fp"],
            ["A1", "320193", "APPLE", "10-K", "20240930", "2024", "FY"],
        ]
    )
    num = _tsv(
        [
            ["adsh", "tag", "version", "coreg", "ddate", "qtrs", "uom", "value", "footnote"],
            ["A1", "Revenues", "us-gaap/2024", "SUB", "20240930", "4", "USD", "5000000000", ""],
            ["A1", "Revenues", "us-gaap/2024", "", "20240930", "4", "USD", "391000000000", ""],
        ]
    )
    income = frames_from_fsds(sub, num, {320193})[320193][("income", "annual")].set_index("period")
    assert income.loc["2024-09-30", "TotalRevenue"] == 391000000000.0  # consolidated, not the 5e9 coreg


def test_iter_fsds_reads_the_zip(tmp_path) -> None:
    zip_path = tmp_path / "2024q1.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("sub.txt", SUB)
        archive.writestr("num.txt", NUM)
    got = dict(iter_fsds(zip_path, {320193}))
    assert set(got) == {320193}
    assert ("income", "annual") in got[320193]


def test_recent_quarters_returns_completed_quarters_newest_first() -> None:
    from datetime import date

    from crible.providers.edgar_fsds import recent_quarters

    # mid-Q3 2024 → the last completed quarters are Q2-2024, Q1-2024, Q4-2023
    assert recent_quarters(3, today=date(2024, 8, 15)) == [(2024, 2), (2024, 1), (2023, 4)]


class _ZipResp:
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


class _ZipHttp:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def stream(self, method, url, headers=None):
        return _ZipResp(self.body)


def test_run_fsds_writes_edgar_fsds_raw(tmp_path, monkeypatch) -> None:
    import io

    import duckdb
    import pandas as pd

    from crible.ingest.enrichment import run_fsds
    from crible.universe import bootstrap_universe

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    con = duckdb.connect(str(tmp_path / "crible.duckdb"))
    bootstrap_universe(
        con,
        pd.DataFrame(
            {
                "symbol": ["AAPL"],
                "name": ["Apple"],
                "country": ["United States"],
                "sector": ["Tech"],
                "industry": ["X"],
                "exchange": ["NMS"],
                "currency": ["USD"],
            }
        ),
    )
    con.close()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("sub.txt", SUB)
        archive.writestr("num.txt", NUM)

    outcome = run_fsds([(2024, 1)], ticker_map={"AAPL": 320193}, http=_ZipHttp(buf.getvalue()))

    assert outcome["enriched"] == 1
    assert list(tmp_path.glob("raw/provider=edgar-fsds/symbol=AAPL/*.parquet"))
    # and the mirror kept the archive for offline reuse
    assert (tmp_path / "mirror" / "edgar-fsds" / "2024q1.zip").exists()


def _fsds_zip(fiscal_ends: list[str], cik: str = "1652044", revenue0: float = 100.0) -> bytes:
    import io

    sub = _tsv(
        [
            ["adsh", "cik", "name", "form", "period", "fy", "fp"],
            [
                f"0000000000-{fiscal_ends[0][2:4]}-000001",
                cik,
                "ALPHABET",
                "10-K",
                fiscal_ends[0],
                fiscal_ends[0][:4],
                "FY",
            ],
        ]
    )
    rows = [["adsh", "tag", "version", "coreg", "ddate", "qtrs", "uom", "value", "footnote"]]
    for i, end in enumerate(fiscal_ends):
        rows.append(
            [
                f"0000000000-{fiscal_ends[0][2:4]}-000001",
                "Revenues",
                "us-gaap/2024",
                "",
                end,
                "4",
                "USD",
                str(revenue0 + i),
                "",
            ]
        )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("sub.txt", sub)
        archive.writestr("num.txt", _tsv(rows))
    return buf.getvalue()


class _QuarterHttp:
    """One archive per quarter URL."""

    def __init__(self, bodies: dict[str, bytes]) -> None:
        self.bodies = bodies

    def stream(self, method, url, headers=None):
        name = url.rsplit("/", 1)[-1].removesuffix(".zip").removesuffix("_notes")
        return _ZipResp(self.bodies[name])


def _us_universe(tmp_path, symbols: list[str]) -> None:
    import duckdb
    import pandas as pd

    from crible.universe import bootstrap_universe

    con = duckdb.connect(str(tmp_path / "crible.duckdb"))
    bootstrap_universe(
        con,
        pd.DataFrame(
            {
                "symbol": symbols,
                "name": symbols,
                "country": ["United States"] * len(symbols),
                "sector": ["Tech"] * len(symbols),
                "industry": ["X"] * len(symbols),
                "exchange": ["NMS"] * len(symbols),
                "currency": ["USD"] * len(symbols),
            }
        ),
    )
    con.close()


def test_run_fsds_accumulates_history_across_quarters_and_share_classes(tmp_path, monkeypatch) -> None:
    """Two archives → 2021-2023 all present (the later write used to replace
    the earlier one), and GOOG + GOOGL (one CIK) both get the data."""
    from crible.compute.snapshot import latest_raw_frames
    from crible.ingest.enrichment import run_fsds
    from crible.providers.edgar_fsds import quarter_url

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["GOOG", "GOOGL"])
    bodies = {
        quarter_url(2024, 1).rsplit("/", 1)[-1].removesuffix(".zip"): _fsds_zip(
            ["20231231", "20221231"], revenue0=300.0
        ),
        quarter_url(2023, 1).rsplit("/", 1)[-1].removesuffix(".zip"): _fsds_zip(
            ["20221231", "20211231"], revenue0=200.0
        ),
    }
    run_fsds(
        [(2024, 1), (2023, 1)], ticker_map={"GOOG": 1652044, "GOOGL": 1652044}, http=_QuarterHttp(bodies)
    )

    for symbol in ("GOOG", "GOOGL"):
        income = latest_raw_frames(tmp_path, symbol, provider="edgar-fsds")[("income", "annual")]
        revenue = income.set_index("period")["TotalRevenue"]
        assert sorted(revenue.index) == ["2021-12-31", "2022-12-31", "2023-12-31"], symbol
        assert revenue["2022-12-31"] == 301.0  # the newer archive wins its periods

    # a later run on the old quarter alone keeps what the raw layer already has
    run_fsds([(2023, 1)], ticker_map={"GOOG": 1652044}, http=_QuarterHttp(bodies))
    income = latest_raw_frames(tmp_path, "GOOG", provider="edgar-fsds")[("income", "annual")]
    assert "2023-12-31" in set(income["period"])


def test_frames_from_fsds_the_latest_filed_report_of_a_quarter_stands() -> None:
    """One quarterly set can hold two reports of a company, a late 10-K and the
    next one, or a 10-K and its 10-K/A: the first row read used to win."""
    sub = [
        ["adsh", "cik", "name", "form", "period", "fy", "fp", "filed"],
        ["A1", "77", "X", "10-K", "20251231", "2025", "FY", "20260210"],
        ["A2", "77", "X", "10-K/A", "20251231", "2025", "FY", "20260320"],
        ["B1", "88", "Y", "10-K", "20241231", "2024", "FY", "20260105"],
        ["B2", "88", "Y", "10-K", "20251231", "2025", "FY", "20260325"],
    ]
    header = ["adsh", "tag", "version", "coreg", "ddate", "qtrs", "uom", "value", "footnote"]

    def fact(adsh: str, tag: str, ddate: str, qtrs: str, value: str) -> list[str]:
        return [adsh, tag, "us-gaap/2025", "", ddate, qtrs, "USD", value, ""]

    num = [
        fact("A1", "Revenues", "20251231", "4", "100"),
        fact("A2", "Revenues", "20251231", "4", "90"),
        fact("A1", "Assets", "20251231", "0", "500"),
        fact("A2", "Assets", "20251231", "0", "480"),
        fact("A2", "Assets", "20250930", "0", "470"),  # a restated quarter, not a year
        fact("B1", "Revenues", "20241231", "4", "10"),
        fact("B2", "Revenues", "20241231", "4", "11"),  # the comparative was restated
    ]
    for rows in (num, num[::-1]):  # whatever the order of the rows
        frames = frames_from_fsds(_tsv(sub), _tsv([header, *rows]), {77, 88})
        assert frames[77][("income", "annual")].to_dict("records") == [
            {"period": "2025-12-31", "TotalRevenue": 90.0}
        ]
        assert frames[77][("balance", "annual")].to_dict("records") == [
            {"period": "2025-12-31", "TotalAssets": 480.0}
        ]
        assert frames[88][("income", "annual")]["TotalRevenue"].tolist() == [11.0]


def test_an_amendment_that_corrects_the_balance_alone_is_read() -> None:
    """Alone in the archive of its quarter, with no income figure next to it,
    the corrected balance was dropped: the wrong one of the 10-K stayed."""
    sub = [
        ["adsh", "cik", "name", "form", "period", "fy", "fp", "filed"],
        ["A2", "77", "X", "10-K/A", "20231231", "2023", "FY", "20240510"],
    ]
    num = [
        ["adsh", "tag", "version", "coreg", "ddate", "qtrs", "uom", "value", "footnote"],
        ["A2", "Assets", "us-gaap/2023", "", "20231231", "0", "USD", "4800", ""],
        ["A2", "Assets", "us-gaap/2023", "", "20230930", "0", "USD", "4700", ""],  # a quarter
    ]
    frames = frames_from_fsds(_tsv(sub), _tsv(num), {77})
    assert frames[77][("balance", "annual")].to_dict("records") == [
        {"period": "2023-12-31", "TotalAssets": 4800.0}
    ]


def test_an_amendment_of_a_later_quarter_keeps_the_figures_it_does_not_correct(tmp_path, monkeypatch) -> None:
    """The 10-K is in the archive of the first quarter, its 10-K/A, which
    corrects the revenue and nothing else, in the one of the second: the
    amended year had no earnings left."""
    import io

    from crible.compute.snapshot import latest_raw_frames
    from crible.ingest.enrichment import run_fsds

    def archive(form: str, adsh: str, filed: str, facts: list[tuple[str, str, str, str]]) -> bytes:
        sub = [["adsh", "cik", "name", "form", "period", "fy", "fp", "filed"]]
        sub += [[adsh, "77", "X", form, "20231231", "2023", "FY", filed]]
        num = [["adsh", "tag", "version", "coreg", "ddate", "qtrs", "uom", "value", "footnote"]]
        num += [[adsh, tag, "us-gaap/2023", "", ddate, qtrs, "USD", v, ""] for tag, ddate, qtrs, v in facts]
        body = io.BytesIO()
        with zipfile.ZipFile(body, "w") as bundle:
            bundle.writestr("sub.txt", _tsv(sub))
            bundle.writestr("num.txt", _tsv(num))
        return body.getvalue()

    original = [
        ("Revenues", "20231231", "4", "1000"),
        ("Revenues", "20221231", "4", "900"),
        ("NetIncomeLoss", "20231231", "4", "120"),
        ("NetIncomeLoss", "20221231", "4", "90"),
        ("OperatingIncomeLoss", "20231231", "4", "170"),
        ("Assets", "20231231", "0", "5000"),
        ("StockholdersEquity", "20231231", "0", "2000"),
        ("NetCashProvidedByUsedInOperatingActivities", "20231231", "4", "150"),
    ]
    bodies = {
        "2024q1": archive("10-K", "A1", "20240215", original),
        "2024q2": archive("10-K/A", "A2", "20240510", [("Revenues", "20231231", "4", "980")]),
    }
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["X"])

    def figures(quarters) -> dict[str, dict]:
        run_fsds(quarters, ticker_map={"X": 77}, http=_QuarterHttp(bodies))
        frames = latest_raw_frames(tmp_path, "X", provider="edgar-fsds")
        return {
            statement: {
                row["period"][:4]: {k: v for k, v in row.items() if k != "period" and not k.startswith("_")}
                for row in frame.to_dict("records")
            }
            for (statement, _), frame in frames.items()
        }

    expected = {
        "income": {
            "2022": {"TotalRevenue": 900.0, "NetIncome": 90.0, "OperatingIncome": None},
            "2023": {"TotalRevenue": 980.0, "NetIncome": 120.0, "OperatingIncome": 170.0},
        },
        "balance": {"2023": {"TotalAssets": 5000.0, "StockholdersEquity": 2000.0}},
        "cashflow": {"2023": {"OperatingCashFlow": 150.0}},
    }

    def blank(found: dict) -> dict:
        return {
            s: {y: {k: None if v != v else v for k, v in row.items()} for y, row in years.items()}
            for s, years in found.items()
        }

    assert blank(figures([(2024, 2), (2024, 1)])) == expected
    # the night the older archive leaves the window, the raw layer has the rest
    assert blank(figures([(2024, 2)])) == expected


def test_an_amendment_stays_when_its_archive_does_not_come_down(tmp_path, monkeypatch) -> None:
    """The 10-K/A of the second quarter had corrected 1000 to 980. One night
    that archive answered an error, the one of the first quarter came down,
    and the figure went back to 1000."""
    from crible.compute.snapshot import latest_raw_frames
    from crible.ingest.enrichment import run_fsds

    class Http(_QuarterHttp):
        def stream(self, method, url, headers=None):
            name = url.rsplit("/", 1)[-1].removesuffix(".zip")
            if name not in self.bodies:
                raise ConnectionError(f"{name} did not come down")
            return super().stream(method, url, headers)

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["X"])
    first = _fsds_zip(["20231231", "20221231"], cik="77", revenue0=1000.0)
    amended = _fsds_zip(["20231231"], cik="77", revenue0=980.0)

    def night(quarters, **bodies) -> dict[str, float]:
        import shutil

        shutil.rmtree(tmp_path / "mirror", ignore_errors=True)
        run_fsds(quarters, ticker_map={"X": 77}, http=Http(bodies))
        income = latest_raw_frames(tmp_path, "X", provider="edgar-fsds")[("income", "annual")]
        return dict(zip(income["period"], income["TotalRevenue"]))

    window = [(2024, 2), (2024, 1)]
    good = {"2023-12-31": 980.0, "2022-12-31": 1001.0}
    assert night(window, **{"2024q1": first, "2024q2": amended}) == good
    assert night(window, **{"2024q1": first}) == good
    # a quarter newer than the lost one still corrects what is published
    third = _fsds_zip(["20231231"], cik="77", revenue0=970.0)
    window = [(2024, 3), *window]
    assert night(window, **{"2024q1": first, "2024q3": third}) == good | {"2023-12-31": 970.0}
    # and a company with nothing published yet takes what did come down
    for file in tmp_path.glob("raw/provider=edgar-fsds/symbol=X/*"):
        file.unlink()
    assert night([(2024, 2), (2024, 1)], **{"2024q1": first})["2023-12-31"] == 1000.0


def _members_zip(**members: str) -> bytes:
    import io

    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as bundle:
        for name, text in members.items():
            bundle.writestr(f"{name}.txt", text)
    return body.getvalue()


@pytest.mark.parametrize(
    "broken",
    [
        _members_zip(sub=SUB),
        _members_zip(num=NUM),
        _members_zip(sub=SUB, num="<html>maintenance</html>"),
        _members_zip(sub=SUB, num=""),
        _members_zip(sub=SUB, num=NUM.splitlines()[0]),
        _members_zip(sub="adsh\tcik\n1\t2\n", num=NUM),
        # cut in the middle of a line: the number of that line may be, too
        _members_zip(
            sub=SUB, num=NUM + "0000320193-24-000001\tAssets\tus-gaap/2024\t\t20240930\t0\tUSD\t36498"
        ),
        # and so may the one of a line in the middle
        _members_zip(sub=SUB, num=NUM + "0000320193-24-000001\tAssets\tus-gaap/2024\t\t2024\n" + NUM),
        _members_zip(sub=SUB + "0001652044-25-000001\t1652", num=NUM),
        _members_zip(sub=SUB, num=NUM).replace(b"391035000000", b"999935000000"),  # its checksum is wrong
    ],
)
def test_a_quarter_that_is_not_whole_is_one_that_did_not_come_down(tmp_path, monkeypatch, broken) -> None:
    """An archive without its figures passed for a quarter without a report:
    the older one behind it won back what the newer had corrected, and the
    broken file served as fresh for a month."""
    from crible.compute.snapshot import latest_raw_frames
    from crible.ingest.enrichment import run_fsds

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["GOOGL"])
    quarters = [(2025, 1), (2024, 1)]
    newer = _fsds_zip(["20241231", "20231231"], revenue0=500.0)
    older = _fsds_zip(["20231231", "20221231"], revenue0=100.0)

    def night(first: bytes) -> tuple[dict, dict]:
        for archive in tmp_path.glob("mirror/edgar-fsds/*.meta.json"):
            archive.unlink()  # a runner has no mirror
        http = _QuarterHttp({"2025q1": first, "2024q1": older})
        outcome = run_fsds(quarters, ticker_map={"GOOGL": 1652044}, http=http)
        income = latest_raw_frames(tmp_path, "GOOGL", provider="edgar-fsds")[("income", "annual")]
        return outcome, {p[:4]: r for p, r in zip(income["period"], income["TotalRevenue"], strict=True)}

    figures = {"2024": 500.0, "2023": 501.0, "2022": 101.0}
    outcome, found = night(newer)
    assert outcome["outage"] is None and found == figures
    outcome, found = night(broken)
    assert outcome["outage"].startswith("2025q1") and outcome["quarters"] == ["2024q1 (1)"]
    assert found == figures
    assert not (tmp_path / "mirror/edgar-fsds/2025q1.zip").exists()


def test_a_figure_the_parser_trips_on_is_no_broken_archive(tmp_path, monkeypatch) -> None:
    """One issuer with figures no one had thought of: its quarter was called cut and
    deleted, and the two thousand others of it with it."""
    from crible.compute.snapshot import latest_raw_frames
    from crible.ingest.enrichment import run_fsds
    from crible.providers import edgar_fsds

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _us_universe(tmp_path, ["GOOGL", "AAPL"])
    tickers = {"GOOGL": 1652044, "AAPL": 320193}
    both = _fsds_zip(["20241231", "20231231"], revenue0=500.0)
    apple = _fsds_zip(["20241231", "20231231"], cik="320193", revenue0=700.0)

    def lines(body: bytes, name: str) -> str:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            return archive.read(f"{name}.txt").decode()

    members = {
        name: lines(both, name)
        + "\n"
        + "\n".join(lines(apple, name).splitlines()[1:]).replace("-000001", "-000002")
        for name in ("sub", "num")
    }
    http = _QuarterHttp({"2025q1": _members_zip(**members), "2024q1": _fsds_zip(["20231231"], revenue0=1.0)})
    read = edgar_fsds.columns_of

    def trips(facts):
        if facts.get("Revenues") == 500.0:
            raise TypeError("unsupported operand")
        return read(facts)

    def revenue(symbol: str) -> dict[str, float]:
        frames = latest_raw_frames(tmp_path, symbol, provider="edgar-fsds")
        income = frames.get(("income", "annual"), pd.DataFrame({"period": [], "TotalRevenue": []}))
        return dict(zip(income["period"], income["TotalRevenue"], strict=True))

    quarters = [(2025, 1), (2024, 1)]
    run_fsds(quarters, ticker_map=tickers, http=http)
    held = revenue("GOOGL")
    assert held["2023-12-31"] == 501.0
    monkeypatch.setattr(edgar_fsds, "columns_of", trips)
    outcome = run_fsds(quarters, ticker_map=tickers, http=http)
    assert (tmp_path / "mirror/edgar-fsds/2025q1.zip").exists()
    assert outcome["outage"] is None and outcome["quarters"] == ["2025q1 (1)", "2024q1 (1)"]
    assert revenue("AAPL")["2024-12-31"] == 700.0
    assert revenue("GOOGL") == held  # and the older quarter does not win its year back
