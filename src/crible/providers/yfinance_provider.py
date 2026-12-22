"""The primary keyless provider: Yahoo Finance via yfinance (FR-002, ADR-0004).

Thin wrapper: yfinance owns its curl_cffi session (never inject a caching
session); Yahoo depth is ~4 annual periods / 4-5 quarters. Rate-limit errors
are normalised to RateLimitedError so the crawler can back off; a per-call
watchdog is the crawler's job, not ours.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

import pandas as pd

from crible.providers.base import FetchResult, RateLimitedError, StatementPayload

log = logging.getLogger("crible.providers.yfinance")

RATE_LIMIT_MARKERS = ("429", "too many requests", "rate limit", "crumb")


def is_rate_limited(exc: Exception, symbol: str = "") -> bool:
    """Whether a yfinance error is Yahoo throttling. The symbol's own name is
    taken out first: an error that merely cites 4290.T or 1429.HK ("possibly
    delisted") is not a 429."""
    text = str(exc).lower()
    if symbol:
        text = text.replace(symbol.lower(), "")
    return any(marker in text for marker in RATE_LIMIT_MARKERS)


def _yfinance():
    """yfinance, with its errors visible. By default it answers a timeout, a
    refused connection or a 5xx on a statement with an empty frame and a log
    line, exactly like a company without that statement: the crawl then
    counted it as fetched for 90 days."""
    import yfinance as yf

    yf.config.debug.hide_exceptions = False
    return yf


def _or_none(get: Callable[[], pd.DataFrame | None]) -> pd.DataFrame | None:
    """The frame, or None when Yahoo ANSWERED that it has none: a 404, no
    price for the ticker, or an empty statement (yfinance has no class of its
    own for that one, it is a bare YFException)."""
    from yfinance.exceptions import YFException, YFTickerMissingError

    try:
        return get()
    except YFTickerMissingError:
        return None
    except YFException as exc:
        if type(exc) is not YFException:  # rate limited, Yahoo down
            raise
        return None
    except Exception as exc:  # noqa: BLE001 — the HTTP client's class varies with yfinance
        if getattr(getattr(exc, "response", None), "status_code", None) != 404:
            raise
        return None


def _normalise(frame: pd.DataFrame | None) -> pd.DataFrame | None:
    if frame is None or frame.empty:
        return None
    out = frame.T.reset_index().rename(columns={"index": "period"})
    out["period"] = out["period"].astype(str)
    out.columns = [str(c) for c in out.columns]
    return out


class YFinanceProvider:
    id = "yfinance"
    kind = "keyless"
    # 3 statement types × 2 freqs + 1 history call + 1 profile call (the
    # statements' currency) — charged against the budget up front
    requests_per_fetch = 8

    def enabled(self, env: dict[str, str]) -> bool:
        return True

    def fetch_statements(self, symbol: str) -> FetchResult:
        try:
            ticker = _yfinance().Ticker(symbol)
            statements: list[StatementPayload] = []
            getters = {
                "income": ticker.get_income_stmt,
                "balance": ticker.get_balance_sheet,
                "cashflow": ticker.get_cash_flow,
            }
            for statement_type, getter in getters.items():
                for freq in ("yearly", "quarterly"):
                    frame = _normalise(_or_none(lambda: getter(freq=freq)))
                    if frame is not None:
                        statements.append(
                            StatementPayload(
                                statement_type=statement_type,
                                freq="annual" if freq == "yearly" else "quarterly",
                                frame=frame,
                            )
                        )
            try:
                prices = _or_none(lambda: ticker.history(period="1y", auto_adjust=False))
            except Exception as exc:  # noqa: BLE001 — the statements in hand are worth keeping
                if not statements or is_rate_limited(exc, symbol):
                    raise
                log.warning("%s: no price bars (%s) — the price refresh will bring them", symbol, exc)
                prices = None
            prices = prices.reset_index() if prices is not None and not prices.empty else None
        except Exception as exc:  # noqa: BLE001 — classify then re-raise
            if is_rate_limited(exc, symbol):
                raise RateLimitedError(str(exc)) from exc
            raise

        # the statements' currency (BREN.JK files in USD, quotes in IDR) and
        # the price's (CCEP.L is listed "EUR" but trades in pence): the
        # snapshot prices the company in the first from the second. Best
        # effort — an unknown currency only means no conversion, never a
        # failed fetch
        info = _profile(ticker) if statements else {}
        currency = _text(info.get("financialCurrency"))
        if currency:
            statements = [
                StatementPayload(p.statement_type, p.freq, p.frame.assign(_currency=currency))
                for p in statements
            ]
        quoted_in = _text(info.get("currency"))
        if quoted_in and prices is not None:
            prices = prices.assign(_quote_currency=quoted_in)
        return FetchResult(symbol=symbol, provider=self.id, statements=statements, prices=prices)


def _profile(ticker) -> dict:
    try:
        info = ticker.get_info()
    except Exception:  # noqa: BLE001 — optional metadata, see the caller
        return {}
    return info if isinstance(info, dict) else {}


def _text(value) -> str | None:
    return (str(value).strip() or None) if value else None
