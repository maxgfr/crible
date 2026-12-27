"""The published OHLCV price series — load, resolve, shard, export.

One logical table (symbol, date, open, high, low, close, adj_close, volume,
source) assembled from two stores: the crawled yfinance daily bars in the raw
layer and the imported dump series in ``data/prices/`` (ADR-0007 — the series
ARE published, superseding the distillate-only policy). Per symbol, one whole
source wins — series from different sources are never mixed, their adjustment
bases differ — and the window is trimmed to the last ``SERIES_WINDOW_DAYS``.

Exported as symbol-sorted, size-bounded Parquet shards so the site stays
range-request friendly and every shard clears GitHub's 100 MB file wall.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pandas as pd

from crible.dataset import is_dataset_file
from crible.ingest.raw import fetched_at, newest_raw_file
from crible.providers.fx import SANTIAGO, dollar_bars, home_closes
from crible.tenure import of_the_company, tenures

SERIES_WINDOW_DAYS = 400  # covers the 1-year chart + the 6-month return base
SERIES_DIR = "prices"
SERIES_COLUMNS = [
    "symbol",
    "date",
    "open",
    "high",
    "low",
    "close",
    "adj_close",
    "volume",
    "source",
]
# tie-break when two sources end on the same date: the crawled bars are the
# canonical layer (the snapshot itself prefers them over the distillate);
# among dumps, defeatbeta refreshes ~weekly and outranks the slower rotations
SOURCE_PRIORITY = {"yfinance": 0, "defeatbeta": 1, "stooq": 2, "huggingface": 3}

# the names this module gives; older ones carried no content id
_SHARD_NAME = re.compile(r"prices-\d{2,}(-[0-9a-f]{12})?\.parquet")
MAX_SHARD_BYTES = 95 * 1024 * 1024  # git refuses files >100 MB — fail early
SHARD_ROW_GROUP = 50_000  # small row groups keep WASM range requests small


def content_id(path: Path) -> str:
    """What a published file is named after when a page reads it by range: a
    page opened before a deploy then gets a 404 and starts over, never the
    byte ranges of two versions."""
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()[:12]


class ShardSizeError(RuntimeError):
    """A written shard would break the 100 MB git wall — refuse to publish."""


def series_dir(data_dir: Path | str) -> Path:
    return Path(data_dir) / SERIES_DIR


def _empty() -> pd.DataFrame:
    return pd.DataFrame(columns=SERIES_COLUMNS)


def normalize_yf_bars(frame: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """Raw yfinance daily bars → the lean series schema.

    The ``Date`` column is tz-aware in the exchange's zone; take the LOCAL
    calendar date (``.dt.date``) — a naive cast converts through UTC and can
    shift European bars a day back.
    """
    date_col = next((c for c in ("Date", "date", "Datetime") if c in frame.columns), None)
    close_col = next((c for c in ("Close", "close") if c in frame.columns), None)
    if date_col is None or close_col is None or not len(frame):
        return _empty()
    out = pd.DataFrame(
        {
            "symbol": symbol,
            "date": pd.to_datetime(pd.to_datetime(frame[date_col], errors="coerce").dt.date),
            "open": pd.to_numeric(frame.get("Open"), errors="coerce"),
            "high": pd.to_numeric(frame.get("High"), errors="coerce"),
            "low": pd.to_numeric(frame.get("Low"), errors="coerce"),
            "close": pd.to_numeric(frame[close_col], errors="coerce"),
            "adj_close": pd.to_numeric(frame.get("Adj Close"), errors="coerce"),
            "volume": pd.to_numeric(frame.get("Volume"), errors="coerce"),
            "source": "yfinance",
        }
    )
    return out.dropna(subset=["date", "close"]).reset_index(drop=True)


def _load_yf_series(data_dir: Path | str, symbol: str | None = None) -> pd.DataFrame:
    """Newest prices-daily raw file per symbol, normalized. One symbol is an
    exact path — never a glob pattern (`/api/prices/*` read every directory)."""
    root = Path(data_dir) / "raw" / "provider=yfinance"
    if symbol is None:
        directories = root.glob("symbol=*")
    else:
        exact = root / f"symbol={symbol.replace('/', '_')}"
        try:
            directories = [exact] if exact.parent == root and exact.is_dir() else []
        except OSError:  # a 255-char symbol: ENAMETOOLONG is a miss, not a 500
            directories = []
    home = home_closes(data_dir) if symbol is None or symbol.endswith(SANTIAGO) else {}
    since = tenures(data_dir)
    parts = []
    for directory in directories:
        newest = newest_raw_file(directory, "prices", "daily")
        if newest is None:
            continue
        raw = pd.read_parquet(newest)
        name = (
            raw["_symbol"].iloc[0]
            if "_symbol" in raw.columns and len(raw)
            else (directory.name.split("=", 1)[1])
        )
        if fetched_at(newest) < since.get(str(name), 0.0):
            continue  # the bars of the company that had the ticker before
        parts.append(normalize_yf_bars(dollar_bars(raw, str(name), home), str(name)))
    return _concat(parts)


def _load_store_series(data_dir: Path | str, symbol: str | None = None) -> pd.DataFrame:
    """The imported dump series (data/prices/<source>[-<market>].parquet),
    lean schema; one symbol reads only its rows (parquet filter pushdown)."""
    parts = []
    for file in series_stores(data_dir):
        if symbol is None:
            table = pd.read_parquet(file)
        else:
            table = pd.read_parquet(file, filters=[("symbol", "==", symbol)])
        if len(table):
            parts.append(table.assign(date=pd.to_datetime(table["date"])))
    table = _concat(parts)
    return table[of_the_company(table, data_dir)]


def series_stores(data_dir: Path | str) -> list[Path]:
    """The stores of the imports. A copy or a table of the user's next to them
    is none: its rows would be published."""
    files = sorted(series_dir(data_dir).glob("*.parquet"))
    return [file for file in files if is_dataset_file(f"{SERIES_DIR}/{file.name}")]


def write_series(data_dir: Path | str, source: str, frame: pd.DataFrame) -> Path:
    """Whole-file replace of one source's series store (temp-then-rename)."""
    directory = series_dir(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    final = directory / f"{source}.parquet"
    tmp = directory / f".tmp-{source}.parquet"
    out = frame[SERIES_COLUMNS].sort_values(["symbol", "date"]).reset_index(drop=True)
    out["date"] = pd.to_datetime(out["date"]).dt.date
    out.to_parquet(tmp, index=False)
    tmp.rename(final)
    return final


def _concat(parts: list[pd.DataFrame]) -> pd.DataFrame:
    # concat with an empty object-dtype frame degrades the date column
    parts = [p for p in parts if len(p)]
    return pd.concat(parts, ignore_index=True) if parts else _empty()


def _resolve(candidates: pd.DataFrame, window_days: int) -> pd.DataFrame:
    """Per symbol: the source with the newest bar wins WHOLE (adjustment bases
    differ across sources — never mix rows), then trim to the window."""
    if not len(candidates):
        return _empty()
    candidates = candidates.assign(date=pd.to_datetime(candidates["date"]))
    latest = candidates.groupby(["symbol", "source"], as_index=False)["date"].max()
    latest["_priority"] = latest["source"].map(SOURCE_PRIORITY).fillna(len(SOURCE_PRIORITY))
    winners = latest.sort_values(
        ["symbol", "date", "_priority"], ascending=[True, False, True]
    ).drop_duplicates("symbol")[["symbol", "source"]]
    resolved = candidates.merge(winners, on=["symbol", "source"])
    cutoff = resolved.groupby("symbol")["date"].transform("max") - pd.Timedelta(days=window_days)
    resolved = resolved[resolved["date"] > cutoff]
    return resolved[SERIES_COLUMNS].sort_values(["symbol", "date"]).reset_index(drop=True)


def load_all_series(data_dir: Path | str, window_days: int = SERIES_WINDOW_DAYS) -> pd.DataFrame:
    """Every symbol's resolved, windowed series — the export's input."""
    candidates = _concat([_load_yf_series(data_dir), _load_store_series(data_dir)])
    return _resolve(candidates, window_days)


def load_symbol_series(
    data_dir: Path | str, symbol: str, window_days: int = SERIES_WINDOW_DAYS
) -> pd.DataFrame:
    """One symbol's resolved series — the API path (reads only its files)."""
    candidates = _concat([_load_yf_series(data_dir, symbol), _load_store_series(data_dir, symbol)])
    return _resolve(candidates, window_days)


def export_price_shards(
    data_dir: Path | str,
    out_dir: Path | str,
    max_rows_per_shard: int = 2_000_000,
    window_days: int = SERIES_WINDOW_DAYS,
) -> dict | None:
    """Write symbol-sorted shards to ``out_dir`` and return the manifest block.

    Greedy-packs WHOLE symbols per shard (disjoint symbol ranges → DuckDB's
    zone maps prune non-matching shards on a footer read). Stale shards from a
    previous export are removed first. None when no series exist — prices are
    an enrichment, never a gate.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for stale in list(out.iterdir()):
        if _SHARD_NAME.fullmatch(stale.name):
            stale.unlink()

    series = load_all_series(data_dir, window_days=window_days)
    if not len(series):
        return None

    counts = series.groupby("symbol", sort=True).size()
    batches: list[list[str]] = [[]]
    rows_in_batch = 0
    for symbol, rows in counts.items():
        if batches[-1] and rows_in_batch + rows > max_rows_per_shard:
            batches.append([])
            rows_in_batch = 0
        batches[-1].append(str(symbol))
        rows_in_batch += rows

    series = series.set_index("symbol", drop=False)
    shards = []
    for index, symbols in enumerate(batches):
        file = out / f"prices-{index:02d}.parquet"  # named after its content below
        part = series.loc[symbols].reset_index(drop=True)
        part["date"] = part["date"].dt.date
        part.to_parquet(file, index=False, row_group_size=SHARD_ROW_GROUP)
        size = file.stat().st_size
        if size > MAX_SHARD_BYTES:
            raise ShardSizeError(
                f"{file.name} is {size} bytes (> {MAX_SHARD_BYTES}) — lower"
                " max_rows_per_shard before this hits GitHub's 100 MB wall"
            )
        file = file.rename(out / f"prices-{index:02d}-{content_id(file)}.parquet")
        shards.append(
            {
                "file": file.name,
                "rows": int(len(part)),
                "bytes": int(size),
                "min_symbol": symbols[0],
                "max_symbol": symbols[-1],
            }
        )

    return {
        "symbols": int(series["symbol"].nunique()),
        "bars": int(len(series)),
        "window_days": window_days,
        "max_date": str(series["date"].max().date()),
        "shards": shards,
    }
