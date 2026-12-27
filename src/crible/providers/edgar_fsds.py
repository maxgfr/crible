"""SEC Financial Statement Data Sets — deep 'as-filed' US history (public domain).

companyfacts (provider='edgar') gives the latest restated US figures but crible
caps it at 8 fiscal years; the quarterly FSDS ZIPs carry the flat 'as filed'
numbers back to 2009. This provider parses one quarterly ZIP's sub.txt + num.txt
into crible's canonical frames under provider='edgar-fsds', reusing EDGAR's
us-gaap CONCEPT_MAP, and reconcile merges it *under* companyfacts (merge_audited:
companyfacts wins recent periods, FSDS backfills the deep history). Fully
redistributable — US-government work.
"""

from __future__ import annotations

import csv
import io
import logging
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Iterator

import pandas as pd

from crible.providers.edgar import (
    ANNUAL_FORMS,
    CONCEPT_MAP,
    CONCEPT_STATEMENTS,
    NEGATED_CONCEPTS,
    SHARE_COLUMNS,
    plausible_shares,
    STATEMENT_OF,
    columns_of,
)

log = logging.getLogger("crible.providers.edgar_fsds")

# the columns without which no figure is read: an older quarter has no
# `segments`, and one without `filed` or `period` still has its figures
_MEMBERS = {
    "sub.txt": {"adsh", "cik", "form", "fp"},
    "num.txt": {"adsh", "tag", "ddate", "qtrs", "uom", "value"},
}


class FsdsError(ValueError):
    """The archive is not a whole quarter."""


def _int(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _period(date) -> str | None:
    """20251231 → 2025-12-31, the spelling of both files."""
    date = str(date or "")
    return f"{date[:4]}-{date[4:6]}-{date[6:8]}" if len(date) == 8 and date.isdigit() else None


def _wanted_adsh(sub_reader, ciks: set[int]) -> dict[str, tuple[int, str, bool, str | None]]:
    """{adsh: (cik, filing date, amended, fiscal year end)} for the annual
    (10-K/20-F/40-F or their /A, fp=FY) submissions of wanted CIKs."""
    wanted: dict[str, tuple[int, str, bool, str | None]] = {}
    for row in sub_reader:
        cik, filed_as = _int(row.get("cik")), row.get("form") or ""
        form = filed_as.removesuffix("/A")
        if cik in ciks and form in ANNUAL_FORMS and row.get("fp") == "FY":
            wanted[row.get("adsh")] = (
                cik,
                row.get("filed") or "",
                form != filed_as,
                _period(row.get("period")),
            )
    return wanted


def _accumulate(
    wanted: dict[str, tuple[int, str, bool, str | None]], num_reader
) -> dict[int, dict[tuple[str, str], tuple[float, str]]]:
    """Stream num rows → cik → (period, concept) → (value, filing date). One quarter can hold several reports of a company: of the
    same concept, the latest filed stands (the rule of companyfacts).
    Only full-year durations (qtrs=4) / instants (qtrs=0), USD/shares, WHOLE
    entity (coreg empty — a co-registrant value must never be booked as the
    consolidated figure, F10)."""
    acc: dict[int, dict[tuple[str, str], tuple[float, str]]] = defaultdict(dict)
    # an amendment also restates the balance at quarter ends: not fiscal years.
    # The year it is about is one, even when it corrects the balance alone
    fiscal_ends = {(cik, end) for cik, _, _, end in wanted.values() if end}
    for row in num_reader:
        if row.get("adsh") not in wanted:
            continue
        cik, filed, amended, _ = wanted[row["adsh"]]
        if row.get("segments"):
            continue  # a disaggregated (by segment/geography) value, NOT the
            # consolidated total — only whole-entity facts (segments empty) are
            # the reported figure (real-data: GOOGL revenue $56.8B AsiaPacific
            # vs $350B consolidated). Mirrors ESEF's dimensional-fact skip.
        if row.get("coreg"):
            continue  # co-registrant, not the consolidated entity (F10)
        tag = row.get("tag")
        statement = CONCEPT_STATEMENTS.get(tag)
        if statement is None:
            continue
        column = CONCEPT_MAP.get(tag, ("",))[0]
        want_uom = "shares" if column in SHARE_COLUMNS else "USD"
        if row.get("uom") != want_uom:
            continue
        qtrs = str(row.get("qtrs"))
        if statement == "balance":
            if qtrs != "0":
                continue  # a balance-sheet fact is an instant
        elif qtrs != "4":
            continue  # income/cashflow: full-year duration only (drops interims)
        value = _float(row.get("value"))
        if value is None or not plausible_shares(column, value):
            continue
        if tag in NEGATED_CONCEPTS:
            value = -value
        period = _period(row.get("ddate"))
        if period is None:
            continue
        if tag in CONCEPT_MAP and (not amended or statement != "balance"):
            fiscal_ends.add((cik, period))
        prev = acc[cik].get((period, tag))
        if prev is None or prev[1] < filed:
            acc[cik][(period, tag)] = (value, filed)
    for cik, cells in acc.items():
        for key in [key for key in cells if (cik, key[0]) not in fiscal_ends]:
            del cells[key]
    return acc


def _build_frames(acc) -> dict[int, dict[tuple[str, str], pd.DataFrame] | None]:
    """The frames of each issuer, None for one whose figures cannot be read."""
    result: dict[int, dict[tuple[str, str], pd.DataFrame] | None] = {}
    for cik, cells in acc.items():
        facts: dict[str, dict[str, float]] = defaultdict(dict)
        for (period, concept), (value, _) in cells.items():
            facts[period][concept] = value
        try:
            by_period = {period: columns_of(held) for period, held in facts.items()}
        except Exception as exc:  # noqa: BLE001 — one filing never sinks a quarter
            log.warning("fsds: CIK %010d cannot be read: %r", cik, exc)
            result[cik] = None
            continue
        frames: dict[tuple[str, str], pd.DataFrame] = {}
        for statement in ("income", "balance", "cashflow"):
            columns = [c for c, s in STATEMENT_OF.items() if s == statement]
            rows = []
            for period in sorted(by_period):
                row = {"period": period}
                row.update({c: by_period[period][c] for c in columns if c in by_period[period]})
                if len(row) > 1:
                    rows.append(row)
            if rows:
                frames[(statement, "annual")] = pd.DataFrame(rows)
        if frames:
            result[cik] = frames
    return result


def frames_from_fsds(
    sub_text: str, num_text: str, ciks: set[int]
) -> dict[int, dict[tuple[str, str], pd.DataFrame] | None]:
    """Parse one FSDS quarter (sub.txt + num.txt as text) into canonical frames
    per wanted CIK — the in-memory API (tests). ``iter_fsds`` streams instead."""
    wanted = _wanted_adsh(csv.DictReader(io.StringIO(sub_text), delimiter="\t"), ciks)
    acc = _accumulate(wanted, csv.DictReader(io.StringIO(num_text), delimiter="\t"))
    return _build_frames(acc)


def _rows(archive: zipfile.ZipFile, name: str) -> Iterator[dict]:
    """The rows of one member. A quarter without one of its two files, or with
    another page in its place, is not a quarter without annual reports."""
    member = next((n for n in archive.namelist() if n.rsplit("/", 1)[-1] == name), None)
    if member is None:
        raise FsdsError(f"no {name} in the archive")
    with archive.open(member) as raw:
        reader = csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8", errors="replace"), delimiter="\t")
        missing = _MEMBERS[name].difference(reader.fieldnames or ())
        if missing:
            raise FsdsError(f"{name} has no column {', '.join(sorted(missing))}")
        row, last = None, reader.fieldnames[-1]
        for row in reader:
            if row[last] is None:
                raise FsdsError(f"{name} is cut in line {reader.line_num}")
            yield row
        if row is None:
            raise FsdsError(f"{name} has no row")


def iter_fsds(
    zip_path: Path | str, ciks: set[int]
) -> Iterator[tuple[int, dict[tuple[str, str], pd.DataFrame] | None]]:
    """Yield (cik, frames) for the wanted CIKs from a quarterly FSDS ZIP, None for
    one whose figures cannot be read.

    num.txt (100s of MB) is streamed row by row, never read whole into memory
    (F11) — sub.txt is small and read first to learn the wanted submissions.
    Raises when the archive is not a whole quarter, before the first issuer."""
    with zipfile.ZipFile(zip_path) as archive:
        acc = _accumulate(_wanted_adsh(_rows(archive, "sub.txt"), ciks), _rows(archive, "num.txt"))
    for cik, frames in _build_frames(acc).items():
        yield cik, frames


FSDS_INDEX = "https://www.sec.gov/files/dera/data/financial-statement-data-sets"


def quarter_url(year: int, quarter: int) -> str:
    """The public download URL for one quarterly FSDS archive."""
    return f"{FSDS_INDEX}/{year}q{quarter}.zip"


def and_before(quarters: list[tuple[int, int]], n: int) -> list[tuple[int, int]]:
    """``quarters``, newest first, and the ones before them until there are ``n``."""
    out = list(quarters)
    while out and len(out) < n:
        year, quarter = out[-1]
        out.append((year, quarter - 1) if quarter > 1 else (year - 1, 4))
    return out


def recent_quarters(n: int, today=None) -> list[tuple[int, int]]:
    """The ``n`` most recently COMPLETED calendar quarters, newest first — the
    FSDS archive for the current quarter is not published until it closes."""
    from datetime import date

    today = today or date.today()
    year, quarter = today.year, (today.month - 1) // 3 + 1
    out: list[tuple[int, int]] = []
    for _ in range(max(n, 0)):
        quarter -= 1
        if quarter == 0:
            quarter, year = 4, year - 1
        out.append((year, quarter))
    return out
