"""Which issuer each audited listing's raw files are of, and when its source
was last asked.

``data/issuers.parquet`` travels with the raw layer. Without it a fresh
database (every CI run) had only the files' names to go by: today's mapping
said whose they were, and the stamp of a filing that never changed said it was
due again every night.

An archive published before the file existed says neither. Its raw files are
taken for those of today's issuer and for as fresh as their stamp, which is how
they were read until then: nothing is fetched or written again for it.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd

from crible.ingest.raw import RawInventory, iter_raw_files

log = logging.getLogger("crible.ingest.enrichment")

ISSUERS_NAME = "issuers.parquet"
_COLUMNS = ["provider", "symbol", "issuer", "checked_at", "history_depth"]


class IssuerLog:
    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.rows: dict[tuple[str, str], dict] = {}
        try:
            table = pd.read_parquet(self.data_dir / ISSUERS_NAME, columns=_COLUMNS)
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError) as exc:
            log.warning("%s cannot be read (%s): starting it again from the raw files", ISSUERS_NAME, exc)
            return
        for provider, symbol, issuer, checked_at, depth in table.itertuples(index=False):
            self.rows[(provider, symbol)] = {
                "issuer": issuer,
                "checked_at": float(checked_at),
                "history_depth": None if pd.isna(depth) else int(depth),
            }

    def settle(self, provider: str, mapping: dict, known: dict | None = None) -> list[str]:
        """Bring the provider's files in line with today's ``mapping`` (symbol →
        issuer). The files of a listing whose issuer is another one than
        before go: the figures of one company are never the history of
        another, nor its freshness. ``known`` has the issuers of an operational
        database older than the log. Returns the listings that changed hands."""
        inventory = RawInventory.scan(self.data_dir, only=provider)
        moved = []
        for symbol, now in mapping.items():
            now, files = str(now), inventory.entries.get((provider, symbol.replace("/", "_")))
            row = self.rows.get((provider, symbol))
            before = row["issuer"] if row else (known or {}).get(symbol)
            if before is not None and str(before) != now:
                for _, newest in list((files or {}).values())[:1]:
                    for file in iter_raw_files(newest.parent):
                        file.unlink()
                self.rows.pop((provider, symbol), None)
                moved.append(symbol)
            elif row is None and files:
                stamp, newest = max(files.values(), key=lambda pair: pair[0])
                self.check(
                    provider, symbol, now, stamp, _history_depth(newest) if provider == "esef" else None
                )
            elif row and files:
                # written by a run that was killed before it saved the log
                row["checked_at"] = max(row["checked_at"], *(stamp for stamp, _ in files.values()))
        if moved:
            log.info("%s: %d listing(s) changed issuer, among them %s", provider, len(moved), moved[:5])
        return moved

    def check(self, provider: str, symbol: str, issuer, at: float, depth: int | None = None) -> None:
        """The source answered for this listing at ``at``, with new figures or
        without."""
        self.rows[(provider, symbol)] = {"issuer": str(issuer), "checked_at": at, "history_depth": depth}

    def save(self) -> None:
        if not self.rows and not (self.data_dir / ISSUERS_NAME).exists():
            return
        table = pd.DataFrame(
            [{"provider": p, "symbol": s, **row} for (p, s), row in sorted(self.rows.items())],
            columns=_COLUMNS,
        ).astype({"history_depth": "Int64"})
        tmp = self.data_dir / f".tmp-{ISSUERS_NAME}"
        table.to_parquet(tmp, index=False)
        tmp.rename(self.data_dir / ISSUERS_NAME)


def _history_depth(file: Path) -> int | None:
    """The backfill depth an ESEF file was written with; None: before there was one."""
    try:
        column = pd.read_parquet(file, columns=["_history_depth"])
    except Exception:  # noqa: BLE001 — pre-backfill file without the column
        return None
    return int(column["_history_depth"].iloc[0]) if len(column) else None
