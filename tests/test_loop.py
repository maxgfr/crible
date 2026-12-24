"""The `ingest --loop` service, offline: a table-driven scheduler on an
injected clock. Every task runs on its own interval, a task that raises
never stops the others, and the loop shares run_refresh's stages (universe
export, prune, deferral, heartbeat after compute)."""

from __future__ import annotations

import json

import pandas as pd
import pytest

from crible import config
from crible.ingest.service import LoopTask, Scheduler, run_loop

from tests.test_fr001_universe import fixture_frame
from tests.test_refresh import FakePriceProvider, FakeYfProvider


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.t = start
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


def test_scheduler_runs_each_task_on_its_interval() -> None:
    clock = FakeClock()
    runs: list[tuple[str, float]] = []
    scheduler = Scheduler(
        [
            LoopTask("hourly", 3600, lambda: runs.append(("hourly", clock.t))),
            LoopTask("daily", 86400, lambda: runs.append(("daily", clock.t))),
        ],
        clock=clock.now,
    )
    for _ in range(5):  # five ticks, 30 minutes apart
        scheduler.run_due()
        clock.t += 1800
    assert [name for name, _ in runs].count("hourly") == 3  # t0, +1h, +2h
    assert [name for name, _ in runs].count("daily") == 1


def test_scheduler_survives_a_raising_task() -> None:
    clock = FakeClock()
    runs: list[str] = []

    def boom() -> None:
        raise RuntimeError("upstream down")

    scheduler = Scheduler(
        [LoopTask("broken", 60, boom), LoopTask("healthy", 60, lambda: runs.append("ok"))], clock=clock.now
    )
    outcome = scheduler.run_due()
    assert runs == ["ok"]
    assert "upstream down" in outcome["broken"]["outage"]
    clock.t += 61
    scheduler.run_due()
    assert runs == ["ok", "ok"]  # the broken task does not block the next tick


def test_scheduler_first_run_can_be_deferred() -> None:
    clock = FakeClock()
    runs: list[str] = []
    scheduler = Scheduler(
        [LoopTask("universe", 7 * 86400, lambda: runs.append("u"), last=clock.t)], clock=clock.now
    )
    scheduler.run_due()
    assert runs == []  # just bootstrapped — next refresh a week out


@pytest.fixture()
def loop_env(tmp_path, monkeypatch):
    """A first boot, fully offline: fixture universe, fake Yahoo, no network
    reference data (GLEIF/FX/ESEF/EDGAR stubbed)."""
    import crible.ingest.service as service

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CRIBLE_BOOTSTRAP_SAMPLE", "AIR.PA,SAP.DE")
    calls: dict[str, int] = {}

    def stub(name, value=None):
        def fn(*args, **kwargs):
            calls[name] = calls.get(name, 0) + 1
            return value if value is not None else {"enriched": [], "outage": None}

        return fn

    monkeypatch.setattr(service, "run_esef_cycle", stub("esef"))
    monkeypatch.setattr(service, "run_edgar_cycle", stub("edgar"))
    monkeypatch.setattr("crible.providers.gleif.fetch_gleif", stub("gleif", tmp_path / "none"))
    monkeypatch.setattr("crible.providers.fx.fetch_rates", stub("fx", {}))
    return tmp_path, calls


def test_run_loop_offline_two_ticks(loop_env) -> None:
    data, calls = loop_env
    clock = FakeClock()
    run_loop(
        max_ticks=2,
        clock=clock.now,
        sleep=clock.sleep,
        provider=FakeYfProvider(),
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
    )
    # the shared stages the loop used to lack
    assert (data / "universe.parquet").exists()
    assert (data / "snapshot" / "snapshot.parquet").exists()
    heartbeat = json.loads((data / "status.json").read_text())
    assert heartbeat["providers"]["yfinance"] == "healthy"
    assert "coverage_pct" in heartbeat
    # reference data once, not every tick
    assert calls["gleif"] == 1 and calls["fx"] == 1
    assert calls["esef"] == 1 and calls["edgar"] == 1


def test_run_loop_keeps_going_when_a_stage_raises(loop_env, monkeypatch) -> None:
    import crible.ingest.service as service

    data, _ = loop_env

    def broken(*args, **kwargs):
        raise RuntimeError("edgar exploded")

    monkeypatch.setattr(service, "run_edgar_cycle", broken)
    clock = FakeClock()
    run_loop(
        max_ticks=2,
        clock=clock.now,
        sleep=clock.sleep,
        provider=FakeYfProvider(),
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
    )
    assert (data / "snapshot" / "snapshot.parquet").exists()
    heartbeat = json.loads((data / "status.json").read_text())
    assert heartbeat["providers"]["edgar"] == "outage"


def test_run_loop_a_crawl_that_fails_is_not_healthy(loop_env, monkeypatch) -> None:
    import crible.ingest.service as service

    data, _ = loop_env

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(service, "run_once", broken)
    clock = FakeClock()
    run_loop(
        max_ticks=1,
        clock=clock.now,
        sleep=clock.sleep,
        provider=FakeYfProvider(),
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
    )
    assert json.loads((data / "status.json").read_text())["providers"]["yfinance"] == "outage"


def test_run_loop_resumes_the_saved_budget(loop_env) -> None:
    """A restart must not double-spend the rolling hour."""
    import time as _time

    data, _ = loop_env
    data.mkdir(exist_ok=True)
    stamps = [_time.time() - 60] * 100
    (data / "budget-state.json").write_text(json.dumps({"window_seconds": 3600, "stamps": stamps}))
    clock = FakeClock(start=_time.time())
    run_loop(
        max_ticks=1,
        clock=clock.now,
        sleep=clock.sleep,
        provider=FakeYfProvider(),
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
    )
    heartbeat = json.loads((data / "status.json").read_text())
    assert heartbeat["requests_last_hour"] >= 100
    assert config.data_dir() == data
    assert isinstance(pd.read_parquet(data / "universe.parquet"), pd.DataFrame)


def test_run_loop_computes_right_after_an_on_demand_fetch(loop_env, monkeypatch) -> None:
    """A user-requested symbol is published before the tick's crawl cycle
    (which may wait an hour on the token bucket)."""
    import crible.ingest.service as service
    from crible.ingest.requests import request_fetch

    data, _ = loop_env
    order: list[str] = []
    original_compute, original_once = service.run_compute, service.run_once
    monkeypatch.setattr(
        service, "run_compute", lambda **kw: (order.append("compute"), original_compute(**kw))[1]
    )

    def tracked_once(*args, **kwargs):
        order.append("targeted" if kwargs.get("symbols") else "cycle")
        return original_once(*args, **kwargs)

    monkeypatch.setattr(service, "run_once", tracked_once)
    run_loop(
        max_ticks=1,
        clock=FakeClock().now,
        sleep=lambda s: None,
        provider=FakeYfProvider(),
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
    )
    request_fetch(data, "AIR.PA")
    order.clear()
    run_loop(
        max_ticks=1,
        clock=FakeClock().now,
        sleep=lambda s: None,
        provider=FakeYfProvider(),
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
    )
    assert order[:3] == ["targeted", "compute", "cycle"]


def test_run_loop_never_waits_on_the_budget(loop_env, monkeypatch) -> None:
    """A 3 req/h budget: the tick crawls what it can afford and moves on to
    compute and the heartbeat — it used to sleep in the token bucket for up
    to an hour (40 symbols × 8 requests > the budget)."""
    import time as _time

    data, _ = loop_env
    monkeypatch.setenv("CRIBLE_BUDGET_PER_HOUR", "3")
    started = _time.monotonic()
    run_loop(
        max_ticks=2,
        clock=FakeClock().now,
        sleep=lambda s: None,
        provider=FakeYfProvider(),
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
        cycle_limit=40,
    )
    assert _time.monotonic() - started < 30
    heartbeat = json.loads((data / "status.json").read_text())
    assert heartbeat["requests_last_hour"] <= 3
    assert (data / "snapshot" / "snapshot.parquet").exists()


def test_sigterm_stops_the_loop_and_saves_the_budget(loop_env) -> None:
    import os
    import signal

    data, _ = loop_env

    class StopsTheContainer(FakeYfProvider):
        def fetch_statements(self, symbol):
            os.kill(os.getpid(), signal.SIGTERM)
            return super().fetch_statements(symbol)

    run_loop(
        max_ticks=None,
        clock=FakeClock().now,
        sleep=lambda s: None,
        provider=StopsTheContainer(),
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
    )
    state = json.loads((data / "budget-state.json").read_text())
    assert state["stamps"]  # the window spent before the stop survives it
    assert signal.getsignal(signal.SIGTERM) is not None


def test_a_stop_during_the_crawl_skips_compute_and_the_rest_of_the_cycle(loop_env, monkeypatch) -> None:
    import os
    import signal

    import crible.ingest.service as service

    data, calls = loop_env
    fetched: list[str] = []
    computes: list[int] = []
    monkeypatch.setattr(service, "run_compute", lambda **kw: computes.append(1) or 0)

    class StopsOnFirst(FakeYfProvider):
        def fetch_statements(self, symbol):
            fetched.append(symbol)
            if len(fetched) == 1:
                os.kill(os.getpid(), signal.SIGTERM)
            return super().fetch_statements(symbol)

    run_loop(
        max_ticks=None,
        clock=FakeClock().now,
        sleep=lambda s: None,
        provider=StopsOnFirst(),
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
    )
    assert len(fetched) == 1  # the cycle stopped at the next symbol
    assert computes == []  # no compute after the stop
    assert "esef" not in calls  # no scheduled task either


def test_an_on_demand_fetch_never_waits_on_a_spent_budget(loop_env, monkeypatch) -> None:
    """A spent bucket and one pending request: the request stays pending for a
    later tick — it used to sleep ~3,000 s in the token bucket, deaf to SIGTERM."""
    import time as _time

    import crible.ingest.service as service
    from crible.ingest.requests import pending_requests, request_fetch

    data, _ = loop_env
    monkeypatch.setenv("CRIBLE_BUDGET_PER_HOUR", "8")
    run_loop(
        max_ticks=1,
        clock=FakeClock().now,
        sleep=lambda s: None,
        provider=FakeYfProvider(),
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
    )
    (data / "budget-state.json").write_text(
        json.dumps({"window_seconds": 3600, "stamps": [_time.time() - 60] * 8})
    )
    request_fetch(data, "AIR.PA")
    slept: list[float] = []
    original = service._make_crawler

    def no_long_wait(seconds: float) -> None:
        slept.append(seconds)
        if seconds > 1:  # the fake clock never frees the bucket: fail, don't hang
            raise RuntimeError(f"waited {seconds:.0f}s on the budget")

    def recording(*args, **kwargs):
        crawler = original(*args, **kwargs)
        crawler.sleep = no_long_wait
        return crawler

    monkeypatch.setattr(service, "_make_crawler", recording)
    run_loop(
        max_ticks=1,
        clock=FakeClock().now,
        sleep=slept.append,
        provider=FakeYfProvider(),
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
    )
    assert max(slept, default=0) <= 1
    assert pending_requests(data) == ["AIR.PA"]


def test_sigterm_during_a_compute_stops_it_before_the_publish(loop_env, monkeypatch) -> None:
    """A 38 min rebuild outlived the 1 min stop grace period (exit 137): the
    compute checks the stop between symbols and publishes nothing."""
    import os
    import signal

    import crible.compute.snapshot as snap

    data, _ = loop_env
    built: list[str] = []
    original = snap.build_symbol_snapshot

    def stops_the_container(symbol, *args, **kwargs):
        built.append(symbol)
        os.kill(os.getpid(), signal.SIGTERM)
        return original(symbol, *args, **kwargs)

    monkeypatch.setattr(snap, "build_symbol_snapshot", stops_the_container)
    run_loop(
        max_ticks=None,
        clock=FakeClock().now,
        sleep=lambda s: None,
        provider=FakeYfProvider(),
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
    )
    assert len(built) == 1  # the next symbol saw the stop
    assert not (data / "snapshot" / "snapshot.parquet").exists()
    assert json.loads((data / "budget-state.json").read_text())["stamps"]


def test_a_rate_limited_on_demand_batch_stops_and_keeps_its_requests(loop_env, monkeypatch) -> None:
    """The 429 breaker trips inside a targeted crawl: the batch stops there
    (it kept calling Yahoo once per remaining symbol), the run reports
    rate-limited, and the requests it never served stay pending (they were
    cleared as "failed")."""
    import crible.ingest.service as service
    from crible.ingest.budget import TokenBucket
    from crible.ingest.requests import pending_requests, request_fetch
    from crible.providers.base import RateLimitedError

    data, _ = loop_env
    run_loop(
        max_ticks=1,
        clock=FakeClock().now,
        sleep=lambda s: None,
        provider=FakeYfProvider(),
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
    )

    class Limited(FakeYfProvider):
        def fetch_statements(self, symbol):
            self.calls.append(symbol)
            raise RateLimitedError("429 Too Many Requests")

    original = service._make_crawler

    def no_sleep(*args, **kwargs):
        crawler = original(*args, **kwargs)
        crawler.sleep = lambda seconds: None
        return crawler

    monkeypatch.setattr(service, "_make_crawler", no_sleep)
    symbols = list(fixture_frame()["symbol"][:5])
    for symbol in symbols:
        request_fetch(data, symbol)
    provider = Limited()
    budget = TokenBucket(capacity=100, window_seconds=3600)
    served = service._serve_fetch_requests(data, budget, provider)
    assert len(provider.calls) == 3  # three consecutive 429s trip the breaker
    assert served == []
    assert sorted(pending_requests(data)) == sorted(symbols)
    assert json.loads((data / "status.json").read_text())["providers"]["yfinance"] == "rate-limited"


def test_the_loop_goes_on_from_a_restored_dataset(loop_env) -> None:
    """`crible bootstrap`, then the loop: the raw layer says what was crawled
    already, but the new database did not, and the crawl began again from the
    first company."""
    import time

    from crible.ingest.raw import write_raw_statement

    data, _ = loop_env
    yesterday = time.time() - 86400
    write_raw_statement(
        data,
        symbol="AIR.PA",
        provider="yfinance",
        statement_type="income",
        freq="annual",
        frame=pd.DataFrame({"period": ["2025-12-31"], "TotalRevenue": [1.0]}),
        fetched_at=yesterday,
    )
    clock, provider = FakeClock(), FakeYfProvider()
    run_loop(
        max_ticks=1,
        clock=clock.now,
        sleep=clock.sleep,
        provider=provider,
        price_provider=FakePriceProvider(),
        fetch_universe=fixture_frame,
    )
    assert "SAP.DE" in provider.calls
    assert "AIR.PA" not in provider.calls
