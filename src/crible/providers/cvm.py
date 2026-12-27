"""Audited Brazil — CVM open-data DFP bulk (fully-free, ODbL).

dados.cvm.gov.br publishes every listed company's annual statements (DFP,
2010→) as keyless yearly ZIPs of semicolon CSVs, ISO-8859-1, BRL. The charts
of accounts are FIXED, so mapping to crible's yfinance-vocabulary raw is a
table, not a heuristic. Rules, each pinned by a test:

- banks and insurers have charts of their own, where a code means something
  else (2.03 is the equity of a manufacturer, the deposits of a bank): a line
  is read by its code (``CD_CONTA``) AND its standard label (``DS_CONTA``);
- equity is the parent's share, as in every other source: the line includes
  the non-controlling interests, which have a line of their own;
- ``ORDEM_EXERC == 'ÚLTIMO'`` only (drops the restated prior-year duplicate);
- ``ESCALA_MOEDA == 'MIL'`` → ×1000 (values ship in BRL thousands);
- consolidated (``_con``) members win; individual (``_ind``) only fills
  companies absent from consolidated (consolidated-first, like every audited source);
- costs stored negative are NEGATED into crible's positive-cost convention
  (the EDGAR NEGATED_CONCEPTS precedent);
- v1 is annual-only: the ITR quarterlies are cumulative windows (a later,
  separate effort — same care as the TWSE YTD income statements).

Licence: ODbL (attribution + share-alike for the database). Attribution:
*Contém dados públicos da CVM — Comissão de Valores Mobiliários.*
"""

from __future__ import annotations

import csv
import io
import unicodedata
import zipfile
from pathlib import Path

import pandas as pd

DFP_URL = "https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC/DFP/DADOS/dfp_cia_aberta_{year}.zip"
FCA_URL = "https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC/FCA/DADOS/fca_cia_aberta_{year}.zip"
FIRST_DFP_YEAR = 2010

# statement member label → crible statement type
_MEMBER_STATEMENTS = {
    "BPA": "balance",
    "BPP": "balance",
    "DRE": "income",
    "DFC": "cashflow",  # DFC_MD (direct method) or DFC_MI (indirect)
}

# (codes, start of the standard label, yfinance column, rank, negate). The label
# is compared without accents or case; "" where the code means the same thing in
# every chart. Lower rank wins when several lines feed one column ('attributable
# to parent' over the consolidated result). Costs and taxes ship negative in the
# DRE → negate into the positive convention.
_ACCOUNTS: tuple[tuple[tuple[str, ...], str, str, int, bool], ...] = (
    # BPA — assets
    (("1",), "", "TotalAssets", 0, False),
    (("1.01",), "ativo circulante", "CurrentAssets", 0, False),
    (("1.01", "1.01.01"), "caixa e equivalentes de caixa", "CashAndCashEquivalents", 0, False),
    (("1.01.01",), "disponibilidades", "CashAndCashEquivalents", 0, False),
    (("1.01.03",), "contas a receber", "AccountsReceivable", 0, False),
    (("1.01.04",), "estoques", "Inventory", 0, False),
    # BPP — liabilities & equity
    (("2.01",), "passivo circulante", "CurrentLiabilities", 0, False),
    (("2.02.01",), "emprestimos e financiamentos", "LongTermDebt", 0, False),
    (("2.03", "2.05", "2.07", "2.08"), "patrimonio liquido", "StockholdersEquity", 0, False),
    # DRE — income statement
    (("3.01",), "", "TotalRevenue", 0, False),
    (("3.02",), "", "CostOfRevenue", 0, True),
    (("3.03",), "", "GrossProfit", 0, False),
    (("3.05", "3.07"), "resultado antes do resultado financeiro", "OperatingIncome", 0, False),
    (("3.05", "3.07", "3.09"), "resultado antes dos tributos", "PretaxIncome", 0, False),
    (("3.07",), "resultado antes tributacao", "PretaxIncome", 0, False),
    (("3.06", "3.08", "3.10"), "imposto de renda e contribuicao social", "TaxProvision", 0, True),
    (("3.08",), "provisao para ir", "TaxProvision", 0, True),
    (("3.09.01", "3.11.01", "3.13.01"), "atribuido a", "NetIncome", 0, False),
    (("3.09", "3.11", "3.13"), "lucro/prejuizo", "NetIncome", 1, False),
    (("3.11",), "lucro ou prejuizo liquido", "NetIncome", 1, False),
    # DFC — cash flow (direct and indirect methods share the top code)
    (("6.01",), "", "OperatingCashFlow", 0, False),
)
_BY_CODE: dict[str, list[tuple[str, str, int, bool]]] = {}
for _codes, _label, _column, _rank, _negate in _ACCOUNTS:
    for _code in _codes:
        _BY_CODE.setdefault(_code, []).append((_label, _column, _rank, _negate))

# the non-controlling interests, inside the equity block of each chart
_MINORITY = "_minority"
for _code, _label in (
    ("2.03.09", "participacao dos acionistas nao controladores"),
    ("2.07.02", "patrimonio liquido atribuido aos nao controladores"),
    ("2.08.09", "participacao dos acionistas nao controladores"),
):
    _BY_CODE[_code] = [(_label, _MINORITY, 0, False)]


def _account(code: str, label: str) -> tuple[str, int, bool] | None:
    """(column, rank, negate) of one statement line; None when crible has no
    use for it, or when the chart it comes from means something else by it."""
    candidates = _BY_CODE.get(code)
    if candidates is None:
        return None
    folded = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode().lower().strip()
    return next((tuple(rest) for start, *rest in candidates if folded.startswith(start)), None)


def _member_kind(name: str) -> tuple[str, str] | None:
    """'dfp_cia_aberta_DFC_MI_con_2024.csv' → ('DFC', 'con'); None otherwise."""
    stem = name.rsplit("/", 1)[-1]
    if not stem.startswith("dfp_cia_aberta_") or not stem.endswith(".csv"):
        return None
    parts = stem[len("dfp_cia_aberta_") : -len(".csv")].rsplit("_", 2)
    if len(parts) != 3 or parts[1] not in ("con", "ind"):
        return None
    member = parts[0].partition("_")[0]
    return (member, parts[1]) if member in _MEMBER_STATEMENTS else None


def _rows(bundle: zipfile.ZipFile, member: str):
    with bundle.open(member) as handle:
        yield from csv.DictReader(
            io.TextIOWrapper(handle, encoding="latin-1", errors="replace"), delimiter=";"
        )


def parse_dfp(zip_path: Path | str, wanted: set[str]) -> dict[str, dict[tuple[str, str], pd.DataFrame]]:
    """One DFP yearly ZIP → {CNPJ: frames} for the wanted companies.

    Consolidated members win whole statements; ``ÚLTIMO`` rows only; MIL
    scaling; ranked accounts. Of a statement filed again, only the revision
    with the highest ``VERSAO`` is read: a line it left out or left blank never
    falls back on the superseded one. Frames carry a ``period`` column (fiscal
    year end date) in crible's yfinance vocabulary.
    """
    # (cnpj, member, period) → its highest VERSAO; and the lines worth keeping,
    # held until every member was read: only then is that revision known
    newest: dict[tuple[str, str, str], int] = {}
    lines: dict[str, list[tuple[tuple[str, str, str], int, str, int, float]]] = {"con": [], "ind": []}

    with zipfile.ZipFile(zip_path) as bundle:
        for name in bundle.namelist():
            kind = _member_kind(name)
            if kind is None:
                continue
            for row in _rows(bundle, name):
                cnpj, period = row.get("CNPJ_CIA", ""), row.get("DT_FIM_EXERC", "")
                if cnpj not in wanted or row.get("ORDEM_EXERC") != "ÚLTIMO" or not period:
                    continue
                try:
                    version = int(row.get("VERSAO") or 0)
                except ValueError:
                    version = 0
                filed = (cnpj, kind[0], period)
                newest[filed] = max(version, newest.get(filed, version))
                mapped = _account(row.get("CD_CONTA", ""), row.get("DS_CONTA") or "")
                if mapped is None:
                    continue
                column, rank, negate = mapped
                try:
                    value = float(row.get("VL_CONTA", ""))
                except (TypeError, ValueError):
                    continue
                if value == 0 and column == "NetIncome" and rank == 0:
                    continue  # the split was left blank: the consolidated result stands
                if row.get("ESCALA_MOEDA") == "MIL":
                    value *= 1000.0
                lines[kind[1]].append((filed, version, column, rank, -value if negate else value))

    # values[cnpj][statement][period][column] = (rank, value): the best-ranked
    # code wins
    values: dict[str, dict[str, dict[str, dict[str, tuple[int, float]]]]] = {}
    consolidated: set[tuple[str, str]] = set()  # (cnpj, statement) served by _con
    for scope in ("con", "ind"):  # the individual pass sees what the first one claimed
        for filed, version, column, rank, value in lines[scope]:
            cnpj, member, period = filed
            statement = _MEMBER_STATEMENTS[member]
            if version < newest[filed] or (scope == "ind" and (cnpj, statement) in consolidated):
                continue
            if scope == "con":
                consolidated.add((cnpj, statement))
            slot = values.setdefault(cnpj, {}).setdefault(statement, {}).setdefault(period, {})
            if column not in slot or rank < slot[column][0]:
                slot[column] = (rank, value)

    for statements in values.values():
        for columns in statements.get("balance", {}).values():
            minority = columns.pop(_MINORITY, None)
            if minority and "StockholdersEquity" in columns:
                rank, total = columns["StockholdersEquity"]
                columns["StockholdersEquity"] = (rank, total - minority[1])

    frames: dict[str, dict[tuple[str, str], pd.DataFrame]] = {}
    for cnpj, statements in values.items():
        out: dict[tuple[str, str], pd.DataFrame] = {}
        for statement, periods in statements.items():
            records = [
                {"period": period, **{col: val for col, (_, val) in columns.items()}}
                for period, columns in sorted(periods.items())
            ]
            out[(statement, "annual")] = pd.DataFrame(records)
        frames[cnpj] = out
    return frames


# the files of each statement; every archive of CVM has the ten of them
_STATEMENT_MEMBERS = {
    "income": ("DRE",),
    "balance": ("BPA", "BPP"),
    "cashflow": ("DFC_MD", "DFC_MI"),
}


def statements_in(zip_path: Path | str) -> set[tuple[str, str]]:
    """The statements a DFP ZIP has every file of, consolidated and
    individual: what a company has in no line of them, it withdrew."""
    with zipfile.ZipFile(zip_path) as bundle:
        stems = {name.rsplit("/", 1)[-1].rsplit("_", 1)[0] for name in bundle.namelist()}
    return {
        (statement, "annual")
        for statement, members in _STATEMENT_MEMBERS.items()
        if {f"dfp_cia_aberta_{member}_{scope}" for member in members for scope in ("con", "ind")} <= stems
    }


def resolve_cvm(symbols: list[str], fca_zip: Path | str) -> tuple[dict[str, str], list[str]]:
    """Universe ``.SA`` symbols → CNPJ via the FCA trading-code register
    (``Codigo_Negociacao``; one company ⇒ several tickers, all enriched —
    the ESEF dual-listing pattern). Unmatched are counted, never errored."""
    code_to_cnpj: dict[str, str] = {}
    with zipfile.ZipFile(fca_zip) as bundle:
        for member in bundle.namelist():
            if "valor_mobiliario" not in member:
                continue
            for row in _rows(bundle, member):
                code = (row.get("Codigo_Negociacao") or "").strip().upper()
                if not code or (row.get("Data_Fim_Negociacao") or "").strip():
                    continue  # delisted line
                cnpj = row.get("CNPJ_Companhia", "")
                if cnpj:
                    code_to_cnpj[code] = cnpj
    mapping: dict[str, str] = {}
    unmatched: list[str] = []
    for symbol in symbols:
        code = symbol[:-3].upper() if symbol.upper().endswith(".SA") else symbol.upper()
        cnpj = code_to_cnpj.get(code)
        if cnpj:
            mapping[symbol] = cnpj
        else:
            unmatched.append(symbol)
    return mapping, unmatched
