"""The per-symbol stage in several processes.

A full build is one symbol after the other, ~0.1 s each, none depending on
another: 87 of the 155 minutes of a night that rebuilds everything, on one of
the four cores of the runner."""

from __future__ import annotations

import logging
import multiprocessing
from concurrent.futures import ProcessPoolExecutor, wait
from pathlib import Path
from typing import Callable

import numpy as np
import pandas as pd

from crible import config
from crible.ingest.raw import RawInventory

# below this, the reference tables each process reads (~5 s) cost what it saves
MIN_SYMBOLS_PER_WORKER = 250
STOP_POLL_SECONDS = 1.0

_stop = None  # in a worker: the event its parent sets to stop the build


def _start(stop, level: int, formatter: logging.Formatter | None) -> None:
    global _stop
    _stop = stop
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    logging.basicConfig(level=level, handlers=[handler])


def _build_share(kwargs: dict) -> tuple[pd.DataFrame, dict[str, dict] | None]:
    from crible.compute.snapshot import build_symbol_rows

    rows = build_symbol_rows(**kwargs, should_stop=_stop.is_set)
    return rows, kwargs["reference"]


def build_rows(
    data_dir: Path | str,
    symbols: list[str],
    *,
    inventory: RawInventory,
    census: set[str],
    reference: dict[str, dict] | None = None,
    borrowed: dict[str, str] | None = None,
    should_stop: Callable[[], bool] | None = None,
    workers: int | None = None,
) -> pd.DataFrame:
    """``build_symbol_rows``, the symbols dealt out to ``workers`` processes
    (``CRIBLE_COMPUTE_WORKERS``). Same rows in the same order."""
    from crible.compute.snapshot import ComputeStopped, build_symbol_rows

    workers = min(workers or config.compute_workers(), len(symbols) // MIN_SYMBOLS_PER_WORKER)
    if workers < 2:
        return build_symbol_rows(
            data_dir,
            symbols,
            inventory=inventory,
            should_stop=should_stop,
            reference=reference,
            census=census,
            borrowed=borrowed,
        )
    # one in ``workers`` each: the listings of one company, side by side and as
    # heavy as one another, are shared out
    shares = [symbols[start::workers] for start in range(workers)]
    # not a fork: DuckDB and pyarrow hold threads
    context = multiprocessing.get_context("spawn")
    stop = context.Event()
    root = logging.getLogger()
    formatter = root.handlers[0].formatter if root.handlers else None
    if type(formatter) is not logging.Formatter:
        formatter = None  # one of the caller's own may not travel to another process
    with ProcessPoolExecutor(workers, context, _start, (stop, root.level, formatter)) as pool:
        try:
            waiting = {
                pool.submit(
                    _build_share,
                    {
                        "data_dir": data_dir,
                        "symbols": share,
                        "inventory": inventory,
                        "census": census,
                        "reference": None
                        if reference is None
                        else {symbol: reference[symbol] for symbol in share if symbol in reference},
                        "borrowed": borrowed,
                    },
                )
                for share in shares
            }
            built = []
            while waiting:
                done, waiting = wait(waiting, STOP_POLL_SECONDS, "FIRST_COMPLETED")
                built += [future.result() for future in done]
                if should_stop is not None and should_stop():
                    raise ComputeStopped("stopped")
        except BaseException:
            stop.set()
            raise
    if reference is not None:
        for _, records in built:
            reference.update(records)
    parts = [rows for rows, _ in built if not rows.empty]
    if not parts:
        return pd.DataFrame()
    rows = pd.concat(parts, ignore_index=True)
    place = {symbol: n for n, symbol in enumerate(symbols)}
    return rows.iloc[np.argsort(rows["symbol"].map(place), kind="stable")].reset_index(drop=True)
