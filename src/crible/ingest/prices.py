"""FR-011 — price freshness tiering, budget-aware and provenance-dated.

Prices share the ONE Yahoo request budget — yfinance is the only price
source in the keyless core (no redistributable bulk price feed exists).
The priority set gets daily refreshes; everything else rides leftover
budget. Switch rule: 3 consecutive rate-limit failures or hangs (a fetch the
shared watchdog timed out) end the cycle politely — symbols keep their last
price, staleness stays visible via price_asof.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

import pandas as pd

from crible.ingest.budget import TokenBucket
from crible.ingest.raw import newest_raw_file, write_raw_statement
from crible.ingest.watchdog import call_with_timeout
from crible.providers.base import RateLimitedError

log = logging.getLogger("crible.ingest.prices")

MAX_CONSECUTIVE_FAILURES = 3


class PriceProvider(Protocol):
    id: str

    def fetch_prices(self, symbol: str) -> pd.DataFrame | None: ...


@dataclass
class PriceRefreshOutcome:
    refreshed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    aborted: bool = False
    # what the provider did with the requests: « no bars » is an answer, and a
    # symbol the budget skipped was never asked
    answered: int = 0
    failed: int = 0
    rate_limited: bool = False
    unaffordable: int = 0  # not asked: no request left in the hour
    out_of_time: int = 0  # not asked either: the run has a publication to reach
    error: str | None = None

    @property
    def outage(self) -> str | None:
        """Why the provider passes for down, None when it answers."""
        if self.rate_limited or not (self.aborted or (self.failed and not self.answered)):
            return None
        return f"{self.failed} price request(s) failed, the last one: {self.error}"


@dataclass
class PriceRefresher:
    provider: PriceProvider
    budget: TokenBucket
    data_dir: Path
    now: Callable[[], float] = time.time
    fetch_timeout: float = 60.0

    def refresh(self, symbols: list[str], time_budget_seconds: float | None = None) -> PriceRefreshOutcome:
        """``time_budget_seconds``: no request starts after it (None: no limit)."""
        outcome = PriceRefreshOutcome()
        consecutive_failures = 0
        started = time.monotonic()
        for position, symbol in enumerate(symbols):
            if time_budget_seconds is not None and time.monotonic() - started >= time_budget_seconds:
                outcome.skipped.extend(symbols[position:])
                outcome.out_of_time = len(symbols) - position
                break
            if not self.budget.try_acquire():
                outcome.skipped.append(symbol)
                outcome.unaffordable += 1
                continue
            try:
                bars = call_with_timeout(
                    lambda: self.provider.fetch_prices(symbol),
                    self.fetch_timeout,
                    label=f"fetch_prices({symbol})",
                )
            except (RateLimitedError, TimeoutError) as exc:
                # a watchdog timeout is the same signal as a 429 — Yahoo is not
                # serving us: three in a row end the cycle instead of waiting
                # out the full timeout on every remaining symbol
                log.info("price fetch for %s: %s — skipped", symbol, exc)
                consecutive_failures += 1
                outcome.failed, outcome.error = outcome.failed + 1, str(exc)
                outcome.skipped.append(symbol)
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    outcome.aborted = True
                    outcome.rate_limited = isinstance(exc, RateLimitedError)
                    outcome.skipped.extend(symbols[len(outcome.refreshed) + len(outcome.skipped) :])
                    log.warning(
                        "price refresh aborted after %d consecutive rate-limits or hangs — "
                        "remaining symbols keep their last price (visible via price_asof)",
                        consecutive_failures,
                    )
                    break
                continue
            except Exception as exc:  # noqa: BLE001 — one symbol's error: skip, never freeze
                log.info("price fetch failed for %s: %s — skipped", symbol, exc)
                outcome.failed, outcome.error = outcome.failed + 1, str(exc)
                outcome.skipped.append(symbol)
                continue
            consecutive_failures = 0
            outcome.answered += 1
            if bars is None or not len(bars):
                outcome.skipped.append(symbol)
                continue
            write_raw_statement(
                self.data_dir,
                symbol=symbol,
                provider=self.provider.id,
                statement_type="prices",
                freq="daily",
                frame=self._with_quote_currency(symbol, bars),
                fetched_at=self.now(),
            )
            outcome.refreshed.append(symbol)
        return outcome

    def _with_quote_currency(self, symbol: str, bars: pd.DataFrame) -> pd.DataFrame:
        """Carry the quote currency the crawl recorded (GBp for a .L listing)
        over to the refreshed bars. The refresh spends ONE request and gets no
        profile; the snapshot reads only the newest price file, so without
        this a refresh silently put the listing back on its listed currency.
        Best effort — unknown stays unknown."""
        if "_quote_currency" in bars.columns:
            return bars
        directory = (
            Path(self.data_dir)
            / "raw"
            / f"provider={self.provider.id}"
            / f"symbol={symbol.replace('/', '_')}"
        )
        try:
            previous = newest_raw_file(directory, "prices", "daily")
            if previous is None:
                return bars
            known = pd.read_parquet(previous, columns=["_quote_currency"])["_quote_currency"].dropna()
        except (OSError, ValueError, KeyError):  # no such column in the older file, or unreadable
            return bars
        return bars.assign(_quote_currency=str(known.iloc[-1])) if len(known) else bars


def price_gap_symbols(data_dir: Path | str, limit: int | None = None, inventory=None) -> list[str]:
    """Audited-but-never-priced symbols — the top-up set for leftover budget.

    A symbol is a price gap when the raw layer holds fundamentals for it
    (any non-``prices`` statement, e.g. an ESEF/EDGAR filing) but NO price
    source covers it: no raw ``prices-*`` bars from the crawl and no row in
    the ``prices-latest.parquet`` dump distillate. These are exactly the
    listings whose price ratios stay NULL forever — e.g. the ~1.8k FR
    companies with audited ESEF statements that Stooq's bulk dumps (no
    French dump exists) and the budget-bound crawl never reach.
    """
    from crible.ingest.raw import RawInventory

    inventory = inventory if inventory is not None else RawInventory.scan(data_dir)
    # statements only: a crawler meta-none marker (dead ticker) or a crashed
    # write's dotfile is no fundamentals worth a daily price request
    with_fundamentals = inventory.statement_symbols()
    with_raw_prices = inventory.priced_symbols()

    dumped: set[str] = set()
    latest = Path(data_dir) / "prices-latest.parquet"
    if latest.exists():
        quotes = pd.read_parquet(latest, columns=["symbol", "close"])
        dumped = set(quotes.loc[quotes["close"].notna(), "symbol"])

    gaps = sorted(with_fundamentals - with_raw_prices - dumped)

    # same ordering contract as the crawl queue: priority ASC, then symbol —
    # Europe-first, so the audited-EU price gap (the FR case) drains first
    universe = Path(data_dir) / "universe.parquet"
    if universe.exists() and gaps:
        frame = pd.read_parquet(universe, columns=["symbol", "crawl_priority"])
        priority = dict(zip(frame["symbol"], frame["crawl_priority"]))
        fallback = max(priority.values(), default=0) + 1
        gaps.sort(key=lambda s: (priority.get(s, fallback), s))

    return gaps[:limit] if limit is not None else gaps
