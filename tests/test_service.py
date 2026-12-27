"""FIX-003 / F1 — the self-hosted `ingest --loop` must keep ONE rolling rate
budget across cycles (NFR-007, 330 req/h), not reset it every cycle.

`run_loop` calls `run_once` each cycle; `run_once` used to build a fresh
`TokenBucket` every call, so the polite hourly budget was reset every few
seconds and busted in steady state (Yahoo bans). The fix lets the caller own a
long-lived budget (and provider) that `run_once` reuses — mirroring the shared
bucket `run_refresh` already relies on.
"""

from __future__ import annotations

import json

import duckdb
import pandas as pd
import pytest

from crible import config
from crible.ingest.budget import TokenBucket
from crible.ingest.service import _provider_statuses, run_once, run_price_refresh
from crible.ingest.state import update_heartbeat
from crible.providers.base import RateLimitedError
from crible.universe import bootstrap_universe

from tests.test_refresh import FakeYfProvider


def _seed_universe(symbols: list[str]) -> None:
    frame = pd.DataFrame(
        {
            "symbol": symbols,
            "name": symbols,
            "country": ["France"] * len(symbols),
            "sector": ["Industrials"] * len(symbols),
            "industry": ["X"] * len(symbols),
            "exchange": ["PA"] * len(symbols),
            "currency": ["EUR"] * len(symbols),
        }
    )
    con = duckdb.connect(str(config.database_path()))
    bootstrap_universe(con, frame)
    con.close()


@pytest.fixture()
def service_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    config.database_path().parent.mkdir(parents=True, exist_ok=True)
    return tmp_path


def _frame(symbols: list[str]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "symbol": symbols,
            "name": symbols,
            "country": ["France"] * len(symbols),
            "sector": ["Industrials"] * len(symbols),
            "industry": ["X"] * len(symbols),
            "exchange": ["PA"] * len(symbols),
            "currency": ["EUR"] * len(symbols),
        }
    )


def test_maybe_refresh_universe_refreshes_when_due_and_skips_when_fresh(service_env) -> None:
    """FIX-001 / F5 — the self-hosted loop only bootstrapped once, so new
    listings and delistings froze forever. A periodic (weekly) refresh keeps
    the universe current; it must run only when the interval has elapsed."""
    from crible.ingest.service import maybe_refresh_universe

    con = duckdb.connect(str(config.database_path()))
    bootstrap_universe(con, _frame(["AIR.PA"]))
    calls: list[int] = []

    def fake_fetch() -> pd.DataFrame:
        calls.append(1)
        return _frame(["AIR.PA", "MC.PA"])  # a new listing appeared upstream

    # not due yet → no fetch, timestamp unchanged
    t = maybe_refresh_universe(con, last_refresh=1000.0, now=1000.0 + 3600, fetch=fake_fetch)
    assert t == 1000.0 and calls == []

    # due → refresh runs, the new listing is upserted, queue re-seeded
    t = maybe_refresh_universe(con, last_refresh=1000.0, now=1000.0 + 8 * 86400, fetch=fake_fetch)
    assert t == 1000.0 + 8 * 86400 and len(calls) == 1
    assert con.execute("SELECT count(*) FROM companies").fetchone()[0] == 2
    assert con.execute("SELECT count(*) FROM crawl_tasks WHERE symbol = 'MC.PA'").fetchone()[0] == 1
    con.close()


def test_run_once_reuses_a_caller_owned_budget(service_env) -> None:
    _seed_universe(["AIR.PA", "MC.PA", "OR.PA", "SAP.DE"])
    # frozen clock → the window never evicts, so accumulation is unambiguous
    budget = TokenBucket(capacity=330, window_seconds=3600, now=lambda: 1000.0)
    provider = FakeYfProvider()

    run_once(limit=2, budget=budget, provider=provider)
    run_once(limit=2, budget=budget, provider=provider)

    # two cycles × two fetches accumulate in ONE window — the loop's budget is
    # not reset each cycle. With the F1 bug the caller's budget is ignored (0).
    assert budget.used_in_window() == 4
    assert len(provider.calls) == 4


def test_run_once_symbols_crawls_exactly_the_requested_set(service_env) -> None:
    """`ingest --once --symbols OVH.PA` — a targeted crawl outside the queue's
    priority order: the requested symbols are fetched now, nothing else is."""
    _seed_universe(["AIR.PA", "MC.PA", "OVH.PA", "SAP.DE"])
    provider = FakeYfProvider()

    outcome = run_once(limit=50, provider=provider, symbols=["OVH.PA", "MC.PA"])

    assert provider.calls == ["OVH.PA", "MC.PA"]
    assert outcome.fetched == ["OVH.PA", "MC.PA"]
    assert outcome.failed == []
    # the targeted crawl leaves raw statements behind like any cycle
    assert list((config.data_dir() / "raw").glob("provider=yfinance/symbol=OVH.PA/*.parquet"))


def test_status_reports_coverage_by_region_and_parked(service_env) -> None:
    """The marathon plan needs progress visibility: crawled/total per region
    plus the parked count land in the heartbeat (surfaced by `crible status`
    and the workflows' step summaries)."""
    import json

    from crible import config as _config

    frame = _frame(["AIR.PA", "MC.PA", "AAPL"])
    frame.loc[frame["symbol"] == "AAPL", "country"] = "United States"
    con = duckdb.connect(str(config.database_path()))
    bootstrap_universe(con, frame)
    con.close()
    provider = FakeYfProvider()

    run_once(limit=2, provider=provider)  # crawls the 2 highest-priority (EU)

    status = json.loads((_config.data_dir() / "status.json").read_text())
    coverage = status["coverage_by_region"]
    assert coverage["europe"] == {"crawled": 2, "total": 2}
    assert coverage["us"] == {"crawled": 0, "total": 1}
    assert status["parked"] == 0


def test_restore_counts_statement_files_only(service_env) -> None:
    """A price-only refresh yesterday must not push a 200-day-old statement
    crawl 89 days out: prices-daily files are not a crawl."""
    import time as _time

    from crible.ingest.queue import CrawlQueue
    from crible.ingest.raw import write_raw_statement
    from crible.ingest.service import restore_queue_from_raw

    now = _time.time()
    old, recent = now - 200 * 86400, now - 86400
    frame = pd.DataFrame({"period": ["2025"], "TotalRevenue": [1.0]})
    write_raw_statement(
        service_env,
        symbol="A",
        provider="yfinance",
        statement_type="income",
        freq="annual",
        frame=frame,
        fetched_at=old,
    )
    write_raw_statement(
        service_env,
        symbol="A",
        provider="yfinance",
        statement_type="prices",
        freq="daily",
        frame=pd.DataFrame({"Close": [1.0]}),
        fetched_at=recent,
    )
    write_raw_statement(
        service_env,
        symbol="P",
        provider="yfinance",
        statement_type="prices",
        freq="daily",
        frame=pd.DataFrame({"Close": [1.0]}),
        fetched_at=recent,
    )
    # a crashed write's partial never counts either
    partial = (
        service_env
        / "raw"
        / "provider=yfinance"
        / "symbol=A"
        / f".tmp-income-annual-{int(now * 1000):015d}.parquet"
    )
    partial.write_bytes(b"")

    _seed_universe(["A", "P"])
    con = duckdb.connect(str(config.database_path()))
    try:
        CrawlQueue(con)
        assert restore_queue_from_raw(con, service_env) == 1
        rows = dict(con.execute("SELECT symbol, last_crawled_at FROM crawl_tasks").fetchall())
    finally:
        con.close()
    assert rows["A"] == pytest.approx(old, abs=1)
    assert rows["P"] is None


class _DownProvider(FakeYfProvider):
    """Yahoo with every request timing out, except for the symbols it serves."""

    def __init__(self, serves: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.serves = serves

    def fetch_statements(self, symbol: str):
        if symbol in self.serves:
            return super().fetch_statements(symbol)
        raise TimeoutError(f"{symbol}: read timed out")


def _yfinance_status() -> str:
    return json.loads((config.data_dir() / "status.json").read_text())["providers"]["yfinance"]


def test_a_crawl_whose_every_request_failed_is_an_outage(service_env, monkeypatch) -> None:
    """`ingest --once` exited 1 while status.json said « healthy »."""
    from typer.testing import CliRunner

    from crible.cli import app

    _seed_universe(["AIR.PA", "MC.PA", "OR.PA"])
    monkeypatch.setattr("crible.ingest.service.YFinanceProvider", _DownProvider)
    result = CliRunner().invoke(app, ["ingest", "--once", "--symbols", "AIR.PA,MC.PA"])
    assert result.exit_code == 1, result.output
    assert _yfinance_status() == "outage"

    # a cycle with nothing to ask learns nothing: the last known state stays
    run_once(limit=0, provider=FakeYfProvider())
    assert _yfinance_status() == "outage"

    # one answer is enough to say that the source is up
    run_once(symbols=["AIR.PA", "OR.PA"], provider=_DownProvider(serves=("OR.PA",)))
    assert _yfinance_status() == "healthy"


@pytest.mark.parametrize(
    ("result", "crawl", "status"),
    [
        ({}, "healthy", "healthy"),
        ({}, "outage", "outage"),
        ({}, "rate-limited", "rate-limited"),
        ({"crawl": {"outage": "disk full"}}, None, "outage"),
        ({"prices": {"outage": "unreachable"}}, "healthy", "outage"),
        ({"prices": {"refreshed": 3}}, "healthy", "healthy"),
        ({"prices": {"stopped": "rate-limited"}}, "healthy", "rate-limited"),
        ({"prices": {"answered": 3, "outage": None}}, "outage", "outage"),
        ({"prices": {"answered": 3, "outage": None}}, None, "healthy"),
        ({"prices": {"answered": 2, "outage": None, "stopped": "budget, 9 not asked"}}, None, "healthy"),
    ],
)
def test_a_stage_that_failed_is_never_healthy(service_env, result, crawl, status) -> None:
    from crible.ingest.service import _provider_statuses

    assert _provider_statuses(result, "yfinance", crawl)["yfinance"] == status


class _Prices:
    """Answers the symbols it is given an answer for, else raises."""

    id = "yfinance"

    def __init__(self, error: Exception | None = None, **answers) -> None:
        self.error, self.answers = error, answers

    def fetch_prices(self, symbol: str):
        if symbol not in self.answers and self.error is not None:
            raise self.error
        return self.answers.get(symbol)


BARS = pd.DataFrame({"Date": ["2026-07-04"], "Close": [100.0]})


@pytest.mark.parametrize(
    ("prices", "status"),
    [
        (_Prices(TimeoutError("read timed out")), "outage"),
        (_Prices(ConnectionError("no route to host")), "outage"),
        (_Prices(RateLimitedError("429")), "rate-limited"),
        (_Prices(TimeoutError("read timed out"), A=BARS), "outage"),  # it stopped answering
        (_Prices(ConnectionError("reset"), A=BARS), "healthy"),
        (_Prices(ConnectionError("reset"), A=None), "healthy"),  # « no bars » is an answer
        (_Prices(), "healthy"),
    ],
)
def test_a_price_refresh_nobody_answered_is_not_healthy(service_env, monkeypatch, prices, status) -> None:
    """Three timeouts in a row ended the refresh, no price was read, and with
    no crawl due status.json went on saying « healthy »."""
    monkeypatch.setattr("crible.ingest.service.bootstrap_sample", lambda: list("ABCDE"))
    result = {"prices": run_price_refresh(TokenBucket(capacity=100), provider=prices)}
    assert _provider_statuses(result, "yfinance")["yfinance"] == status


def test_a_price_refresh_without_a_request_left_learns_nothing(service_env, monkeypatch) -> None:
    monkeypatch.setattr("crible.ingest.service.bootstrap_sample", lambda: ["A"])
    update_heartbeat(providers={"yfinance": "outage"})
    result = {"prices": run_price_refresh(TokenBucket(capacity=0), provider=_Prices(A=BARS))}
    assert "yfinance" not in _provider_statuses(result, "yfinance")


@pytest.mark.parametrize(
    ("stage", "status"),
    [
        ({"enriched": [], "outage": None, "skipped": "limit 0"}, "outage"),
        ({"enriched": 0, "outage": None, "stopped": "budget"}, "outage"),
        ({"enriched": [], "outage": None}, "outage"),  # nothing was due: nothing was asked
        ({"enriched": ["A"], "outage": None, "stopped": "budget"}, "healthy"),
        ({"enriched": 3, "outage": None, "stopped": "limit"}, "healthy"),
        ({"enriched": ["A"], "outage": "index page 2: timeout"}, "outage"),
        ("downloaded", "healthy"),
        ({"last_good": "HTTP 503"}, "outage"),
        ({"skipped": "operator file"}, "outage"),  # GLEIF was not asked
    ],
)
def test_a_stage_that_asked_nothing_keeps_the_last_known_status(service_env, stage, status) -> None:
    """filings.xbrl.org was down one night; the marathon of the next morning
    runs with --esef-limit 0 and wrote « healthy » over it."""
    from crible.ingest.service import _provider_statuses

    update_heartbeat(providers={"esef": "outage"})
    known = json.loads((config.data_dir() / "status.json").read_text())["providers"]
    assert {**known, **_provider_statuses({"esef": stage})}["esef"] == status


def test_a_stage_with_nothing_known_against_it_is_healthy(service_env) -> None:
    from crible.ingest.service import _provider_statuses

    assert _provider_statuses({"esef": {"enriched": [], "outage": None}}) == {"esef": "healthy"}
    assert _provider_statuses({"esef": {"enriched": [], "skipped": "limit 0"}}) == {}


def test_what_each_stage_did_is_told(service_env) -> None:
    from crible.ingest.service import _stage_outcomes

    result = {
        "gleif": "operator file",
        "fx": {"outage": "ECB unreachable"},
        "esef": {"enriched": ["A", "B"], "outage": None, "stopped": "budget"},
        "edgar": {"enriched": [], "outage": None, "skipped": "limit 0"},
        "fsds": {"enriched": 12, "outage": "2026q3: HTTP 503"},
        "cvm": {"enriched": 4, "outage": None, "skipped": None},
        "prices": {"refreshed": 9, "skipped": 1, "aborted": False, "stopped": None, "outage": None},
        "fetched": 3,
    }
    assert _stage_outcomes(result) == {
        "gleif": "ok",
        "fx": "outage: ECB unreachable",
        "esef": "stopped: budget (2 enriched)",
        "edgar": "skipped: limit 0",
        "fsds": "outage: 2026q3: HTTP 503 (12 enriched)",
        "cvm": "ok (4 enriched)",
        "prices": "ok",
    }


def test_a_gleif_file_of_the_operator_says_nothing_of_gleif(service_env) -> None:
    from crible.ingest.service import _self_heal_reference_data, _stage_outcomes

    update_heartbeat(providers={"gleif": "outage"})
    (service_env / "isin-lei.zip").write_bytes(b"theirs")
    healed = _self_heal_reference_data(service_env, fx=False)
    assert "gleif" not in _provider_statuses(healed)
    assert _stage_outcomes(healed) == {"gleif": "skipped: operator file"}
