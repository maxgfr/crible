"""FR-016 — audited US figures from SEC EDGAR companyfacts (public domain).

The SEC publishes every XBRL fact ever filed, keyless, at
data.sec.gov/api/xbrl/companyfacts/CIK##########.json. We map a conservative
set of us-gaap concepts onto crible's canonical vocabulary and store them as
provider='edgar' raw statements — the audited US layer that outranks scraped
values at reconciliation time, symmetric with ESEF for the EU.

SEC fair-access policy: a declared User-Agent naming the operator with a
contact email — but WITHOUT a URL (the SEC Akamai WAF 403s any UA containing
an http(s) link). config.sec_user_agent() strips URLs defensively. The client
self-limits to 5 req/s on its own bucket — never the Yahoo budget.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import date
from typing import Any

import pandas as pd

from crible.providers.audited import full_year as _full_year

from crible.ingest.budget import TokenBucket

log = logging.getLogger("crible.providers.edgar")

COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
# the same SEC directory, republished in the defeatbeta dataset: www.sec.gov
# 403s a User-Agent without a contact address (the default one), while
# data.sec.gov companyfacts still answer it
COMPANY_TICKERS_MIRROR_URL = (
    "https://huggingface.co/datasets/defeatbeta/yahoo-finance-data/resolve/main/data/US/company_tickers.json"
)
TICKERS_MAX_AGE = 24 * 3600
COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
# the whole US market's XBRL facts in one nightly archive (~1.4 GB) — the
# ADR-0005 scale-up path; never committed, processed then discarded
COMPANYFACTS_BULK_URL = "https://www.sec.gov/Archives/edgar/daily-index/xbrl/companyfacts.zip"
# the bulk archive is ~1.4 GB; anything past this is not it
MAX_BULK_BYTES = 8 * 1024**3

# bound the snapshot's growth: 8 fiscal years is plenty for trends and keeps
# the published parquet well under GitHub's 100 MiB file limit at ~10k issuers
MAX_FISCAL_YEARS = 8
MAX_QUARTERS = 8

# each also counts when it was filed again with corrections ("10-K/A")
ANNUAL_FORMS = ("10-K", "20-F", "40-F")
# a full-year duration, with slack for 52/53-week fiscal calendars
# a DISCRETE quarter (13/14-week calendars land at 84–98 days); the 6/9-month
# YTD durations many 10-Qs carry (~181/273 days) are safely outside — they
# are dropped, never differenced into quarters
QUARTER_DAYS = (70, 100)
# Q4 discrete durations are re-reported inside the 10-K (fp=FY there), so the
# quarterly sink reads annual forms too and does not filter on fp
QUARTERLY_FORMS = ("10-Q", *ANNUAL_FORMS)

# Which reading of the filings a raw file holds, in a column of its own. To raise
# with every change of what a column is read from, together with the engine schema;
# ``as_read_now`` then says what the figures of the former ones are still good for.
# 1 (no column): the cost of the goods sold passed for the cost of revenue, and only
#   the plain tags of the debt were read
# 2: the cost that covers the revenue, the debt whatever its tags, the income and the
#   earnings per share of the common stock
# 3: whose dividends they are, all those of the year, and the earnings per share of the
#   investment companies
PARSER_REVISION = 3
REVISION_COLUMN = "_parser_revision"

# us-gaap concept → (yfinance-vocabulary column, statement type), so
# compute/canonical.py picks the values up unchanged. Ordered: for a column
# fed by several concepts (revenue, cost of revenue), the FIRST concept that
# reported a period keeps it — narrow/classic tags before broad variants.
# TotalDebt and EBIT stay deliberately omitted (no single clean us-gaap
# concept; EBIT derives from pretax + interest in canonical.py); reconcile
# only overrides what audited has.
CONCEPT_MAP: dict[str, tuple[str, str]] = {
    # income statement (duration facts)
    "Revenues": ("TotalRevenue", "income"),
    # a broker's and a utility's total come before the part of it that contracts
    # with customers bring (Interactive Brokers: 6.2 bn dollars and 2.4)
    "RevenuesNetOfInterestExpense": ("TotalRevenue", "income"),
    "RegulatedAndUnregulatedOperatingRevenue": ("TotalRevenue", "income"),
    "RevenueFromContractWithCustomerExcludingAssessedTax": ("TotalRevenue", "income"),
    "SalesRevenueNet": ("TotalRevenue", "income"),
    # the only one of 315 filers of 2025, CrowdStrike, TJX and Valero among them
    "RevenueFromContractWithCustomerIncludingAssessedTax": ("TotalRevenue", "income"),
    "CostOfRevenue": ("CostOfRevenue", "income"),
    # what covers all the revenue for one filer and the drugs or the fuel it
    # sells for the next: see ``_covers_the_revenue``
    "CostOfGoodsAndServicesSold": ("CostOfGoodsSold", "income"),
    "GrossProfit": ("GrossProfit", "income"),
    "OperatingIncomeLoss": ("OperatingIncome", "income"),
    "NetIncomeLoss": ("NetIncome", "income"),
    # filers that stopped tagging NetIncomeLoss (Booking since 2016): the
    # common-shareholder figure first, the minorities-inclusive total last
    "NetIncomeLossAvailableToCommonStockholdersBasic": ("NetIncome", "income"),
    "ProfitLoss": ("NetIncome", "income"),
    "EarningsPerShareBasic": ("BasicEPS", "income"),
    "EarningsPerShareBasicAndDiluted": ("BasicEPS", "income"),
    "InvestmentCompanyInvestmentIncomeLossFromOperationsPerShare": ("BasicEPS", "income"),
    "IncomeTaxExpenseBenefit": ("TaxProvision", "income"),
    "InterestExpense": ("InterestExpense", "income"),
    "WeightedAverageNumberOfSharesOutstandingBasic": ("BasicAverageShares", "income"),
    # SG&A → Beneish SGAI on audited-only symbols
    "SellingGeneralAndAdministrativeExpense": ("SellingGeneralAndAdministration", "income"),
    # pretax income (standard us-gaap tags, continuing operations — a small
    # documented deviation): unlocks the EBIT derivation (pretax + interest,
    # canonical.py) → Altman x3, Greenblatt yield, interest coverage for
    # audited-only US symbols
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest": (
        "PretaxIncome",
        "income",
    ),
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments": (
        "PretaxIncome",
        "income",
    ),
    # balance sheet (instant facts)
    "Assets": ("TotalAssets", "balance"),
    "AssetsCurrent": ("CurrentAssets", "balance"),
    "Liabilities": ("TotalLiabilitiesNetMinorityInterest", "balance"),
    "LiabilitiesCurrent": ("CurrentLiabilities", "balance"),
    "StockholdersEquity": ("StockholdersEquity", "balance"),
    # period-end share count (instant) → canonical shares_outstanding_end,
    # what market cap / P/B multiply; the weighted average stays the EPS base
    "CommonStockSharesOutstanding": ("OrdinarySharesNumber", "balance"),
    "RetainedEarningsAccumulatedDeficit": ("RetainedEarnings", "balance"),
    "InventoryNet": ("Inventory", "balance"),
    "AccountsReceivableNetCurrent": ("AccountsReceivable", "balance"),
    "AccountsPayableCurrent": ("AccountsPayable", "balance"),
    "CashAndCashEquivalentsAtCarryingValue": ("CashAndCashEquivalents", "balance"),
    # ASU 2016-18 combined tag (includes restricted cash — a documented
    # approximation): many post-2016 filers report ONLY this one; the classic
    # narrow tag above wins whenever both exist
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": ("CashAndCashEquivalents", "balance"),
    "PropertyPlantAndEquipmentNet": ("NetPPE", "balance"),
    # ASC 842 combined presentation (finance-lease ROU assets included — a
    # documented approximation): some filers stopped tagging the narrow PPE
    # concept entirely (observed on HSIC from FY2022)
    "PropertyPlantAndEquipmentAndFinanceLeaseRightOfUseAssetAfterAccumulatedDepreciationAndAmortization": (
        "NetPPE",
        "balance",
    ),
    # gross PPE → Montier's depreciation-rate flag on audited-only symbols
    "PropertyPlantAndEquipmentGross": ("GrossPPE", "balance"),
    # exactly yfinance's non-current LTD → Beneish LVGI + long_term_debt. The
    # lease-combined fallback mirrors yfinance's own
    # LongTermDebtAndCapitalLeaseObligation alias in canonical.py. What a filer
    # with neither says of its debt is read by ``_debt`` below.
    "LongTermDebtNoncurrent": ("LongTermDebt", "balance"),
    "LongTermDebtAndCapitalLeaseObligations": ("LongTermDebt", "balance"),
    # the clean current-side aggregate (current LTD portion + short-term
    # borrowings) → canonical short_term_debt
    "DebtCurrent": ("CurrentDebt", "balance"),
    "Goodwill": ("Goodwill", "balance"),
    # short-term investments — completes Dechow's RSST/FIN inputs on
    # reconciled crawled symbols (audited-only Dechow still needs total_debt,
    # deliberately unmapped). Ordered narrow-classic first.
    "ShortTermInvestments": ("OtherShortTermInvestments", "balance"),
    "MarketableSecuritiesCurrent": ("OtherShortTermInvestments", "balance"),
    "AvailableForSaleSecuritiesCurrent": ("OtherShortTermInvestments", "balance"),
    # cash flow (duration facts)
    "NetCashProvidedByUsedInOperatingActivities": ("OperatingCashFlow", "cashflow"),
    "PaymentsToAcquirePropertyPlantAndEquipment": ("CapitalExpenditure", "cashflow"),
    "PaymentsToAcquireProductiveAssets": ("CapitalExpenditure", "cashflow"),
    # D&A rides the cash-flow statement → EBITDA (EBIT + D&A, canonical.py),
    # Beneish DEPI, Montier dep-rate. Combined DD&A first (the standard CF
    # reconciliation tag), narrower variants after.
    "DepreciationDepletionAndAmortization": ("DepreciationAndAmortization", "cashflow"),
    "DepreciationAndAmortization": ("DepreciationAndAmortization", "cashflow"),
    "DepreciationAmortizationAndAccretionNet": ("DepreciationAndAmortization", "cashflow"),
    # dividends (common-stock-only first, see ``_dividends``) → shareholder_yield,
    # payout ratio
    "PaymentsOfDividendsCommonStock": ("CashDividendsPaid", "cashflow"),
    "PaymentsOfDividends": ("CashDividendsPaid", "cashflow"),
    # equity issuance → Dechow's issuance flag
    "ProceedsFromIssuanceOfCommonStock": ("CommonStockIssuance", "cashflow"),
}

# SEC reports payments as positive outflows; the canonical (yfinance)
# convention is negative — build_canonical derives FCF as ocf + capex
NEGATED_CONCEPTS = {
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsToAcquireProductiveAssets",
    "PaymentsOfDividendsCommonStock",
    "PaymentsOfDividends",
    "PaymentsOfDividendsPreferredStockAndPreferenceStock",
}

# Debt has no one tag. Most filers split it between the long-term part and its
# current portion, some name each kind of loan, some file the total alone. A name
# that covers others comes with them: the first of a line is the sum of the rest,
# which are one loan each. The loans told by what secures them are the same ones
# told another way.
LONG_TERM_LOANS = (
    (
        "LongTermNotesAndLoans",
        (
            ("LongTermNotesPayable", ("SeniorLongTermNotes", "ConvertibleLongTermNotesPayable")),
            "LongTermLoansPayable",
        ),
    ),
    "LongTermLineOfCredit",
)
CONVERTIBLE = ("ConvertibleDebtNoncurrent", "ConvertibleLongTermNotesPayable")
LONG_TERM_BY_SECURITY = ("SecuredLongTermDebt", "UnsecuredLongTermDebt")
CURRENT_LOANS = (
    ("NotesPayableCurrent", ("SeniorNotesCurrent", "ConvertibleNotesPayableCurrent")),
    "LoansPayableCurrent",
    "LinesOfCreditCurrent",
)
CONVERTIBLE_CURRENT = ("ConvertibleDebtCurrent", "ConvertibleNotesPayableCurrent")
CURRENT_BY_SECURITY = ("SecuredDebtCurrent", "UnsecuredDebtCurrent")
CURRENT_PORTION = ("LongTermDebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent")
SHORT_TERM_BORROWINGS = ("ShortTermBorrowings", "CommercialPaper", "OtherShortTermBorrowings")
# the long-term debt with its current portion, then everything
LONG_TERM_TOTAL = ("LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities", "LongTermDebt")
WHOLE_DEBT = "DebtLongtermAndShorttermCombinedAmount"
# one part of the debt: a total well below it is not the total
PARTS_OF_DEBT = (
    "SeniorNotes",
    "NotesPayable",
    "SubordinatedDebt",
    "AdvancesFromFederalHomeLoanBanks",
    "UnsecuredDebt",
    "SecuredDebt",
    "ConvertibleDebt",
    "ConvertibleNotesPayable",
    "LoansPayable",
)
DEBT_CONCEPTS = (
    "LongTermNotesAndLoans",
    "LongTermNotesPayable",
    "SeniorLongTermNotes",
    "LongTermLoansPayable",
    "LongTermLineOfCredit",
    *CONVERTIBLE,
    *LONG_TERM_BY_SECURITY,
    "NotesPayableCurrent",
    "SeniorNotesCurrent",
    "LoansPayableCurrent",
    "LinesOfCreditCurrent",
    *CONVERTIBLE_CURRENT,
    *CURRENT_BY_SECURITY,
    *CURRENT_PORTION,
    *SHORT_TERM_BORROWINGS,
    *LONG_TERM_TOTAL,
    WHOLE_DEBT,
    *PARTS_OF_DEBT,
)
PART_OF_DEBT_FACTOR = 1.25
SAME_DEBT = 0.02
# what the common stock earns, and what the preferred takes before it
COMMON_INCOME = "NetIncomeLossAvailableToCommonStockholdersBasic"
PREFERRED_DIVIDENDS = "PreferredStockDividendsIncomeStatementImpact"
# what an investment company earned on a share
OF_OPERATIONS = "InvestmentCompanyInvestmentIncomeLossFromOperationsPerShare"
PAID_TO_COMMON, PAID, PAID_TO_PREFERRED = (
    "PaymentsOfDividendsCommonStock",
    "PaymentsOfDividends",
    "PaymentsOfDividendsPreferredStockAndPreferenceStock",
)
# those of the year, as its statement of equity has them
DIVIDENDS_OF_THE_YEAR = ("DividendsCommonStockCash", "DividendsCommonStock")
SAME_YEAR = 0.25
# what a bank earns: no tag of its own for the sum
BANK_REVENUE = ("InterestIncomeExpenseNet", "NoninterestIncome")
# what stands between the gross profit and the operating income
OPERATING_EXPENSES = ("OperatingExpenses", "ResearchAndDevelopmentExpense")
COVERING_COST = 0.03

# concept → the statement it is read from
CONCEPT_STATEMENTS: dict[str, str] = {
    **{concept: statement for concept, (_, statement) in CONCEPT_MAP.items()},
    **dict.fromkeys(DEBT_CONCEPTS, "balance"),
    **dict.fromkeys((*BANK_REVENUE, *OPERATING_EXPENSES, PREFERRED_DIVIDENDS), "income"),
    **dict.fromkeys((PAID_TO_PREFERRED, *DIVIDENDS_OF_THE_YEAR), "cashflow"),
}


def _first_of(facts: dict[str, float], concepts: tuple[str, ...]) -> float | None:
    return next((facts[concept] for concept in concepts if concept in facts), None)


def _sum_of(facts: dict[str, float], concepts: tuple) -> float | None:
    """What the filer names of ``concepts``, one (name, its parts) counted once."""
    held = []
    for concept in concepts:
        if isinstance(concept, str):
            held.append(facts.get(concept))
        else:
            whole, parts = concept
            held.append(facts[whole] if whole in facts else _sum_of(facts, parts))
    known = [value for value in held if value is not None]
    return sum(known) if known else None


def _loans(
    facts: dict[str, float], by_kind: tuple, convertible: tuple[str, str], by_security: tuple[str, str]
) -> tuple[float | None, bool]:
    """The debt of a filer that names its loans only, and whether it is sure: it
    is not when it names them in two ways that differ, for some may be in both."""
    debt, notes = convertible
    kinds = _sum_of(facts, by_kind)
    if debt in facts and notes not in facts:
        kinds = facts[debt] + (kinds or 0.0)
    security = _sum_of(facts, by_security)
    if not kinds or not security:
        return kinds or security or (0.0 if 0.0 in (kinds, security) else None), True
    return max(kinds, security), abs(kinds - security) <= SAME_DEBT * max(kinds, security)


def _debt(facts: dict[str, float], long_term: float | None, current: float | None) -> dict[str, float]:
    """The three debt columns of one balance sheet, ``long_term`` and ``current``
    being those of the plain tags. A total that includes the parts goes before
    their sum. ``DebtUnsettled`` = 1 says that the figures at hand are not the
    debt of the company, for nobody to add them up later."""
    whole, repaid_later = facts.get(WHOLE_DEBT), _first_of(facts, LONG_TERM_TOTAL)
    portion, borrowings = _first_of(facts, CURRENT_PORTION), _first_of(facts, SHORT_TERM_BORROWINGS)
    plain, sided = long_term is not None, current is not None or portion is not None
    sure = True
    if long_term is None:
        long_term, sure = _loans(facts, LONG_TERM_LOANS, CONVERTIBLE, LONG_TERM_BY_SECURITY)
    if current is None:
        # one amount under both names is one debt
        held = {part for part in (portion, borrowings) if part is not None}
        if held:
            current = sum(held)
        else:
            current, known = _loans(facts, CURRENT_LOANS, CONVERTIBLE_CURRENT, CURRENT_BY_SECURITY)
            sure = sure and known
    total = None
    if plain and sided:
        total = long_term + current
        if repaid_later and repaid_later > PART_OF_DEBT_FACTOR * total:
            total = repaid_later  # Rocket Lab's convertible notes, on a line of their own
    elif plain and (current is not None or long_term > 0 or repaid_later):
        # no current tag at all is no current debt, of a company that has some;
        # the long-term total may hold it all already
        total = max(long_term + (current or 0.0), repaid_later or 0.0)
    elif repaid_later is not None and repaid_later >= (long_term or 0.0):
        total, sure = repaid_later + (borrowings or 0.0), True
    elif long_term is not None and (current is not None or long_term > 0):
        total = long_term + (current or 0.0)
    largest = max((facts[concept] for concept in DEBT_CONCEPTS if concept in facts), default=0.0)
    if whole is not None and (whole > (total or 0.0) or (not plain and whole >= largest)):
        # RH names 15 million of its loans, and files the 2,399 it owes
        total, sure = whole, True
    elif whole is not None and not plain and total is not None and whole < (1 - SAME_DEBT) * total:
        sure = False  # one of the two leaves some of the debt out
    if total is not None and (not sure or largest > PART_OF_DEBT_FACTOR * total):
        return _held(LongTermDebt=long_term, CurrentDebt=current, DebtUnsettled=1.0)
    settled = None if total is None else 0.0
    return _held(LongTermDebt=long_term, CurrentDebt=current, TotalDebt=total, DebtUnsettled=settled)


def _held(**columns: float | None) -> dict[str, float]:
    return {column: value for column, value in columns.items() if value is not None}


def _earned_per_share(facts: dict[str, float], columns: dict[str, float]) -> float:
    """An investment company may give the plain name to its interest less its costs, 3.95
    dollars for Main Street, and the other to all that it earned, 5.52: the one that
    makes its income."""
    incomes = [columns[c] for c in ("NetIncome", "NetIncomeCommonStockholders") if c in columns]
    shares, said = columns.get("BasicAverageShares"), columns["BasicEPS"]
    if not shares or not incomes:
        return said
    return min((said, facts[OF_OPERATIONS]), key=lambda each: min(abs(each * shares - i) for i in incomes))


def _dividends(facts: dict[str, float]) -> dict[str, float]:
    """The dividends of a year, those of the common stock where they are told apart
    from the preferred's, and the preferred's. The total instead when those declared in
    the year are near to it and not to what has the name of the common stock: Annaly
    gives it to the 495 million of the next January, of a year in which it paid 1,882."""
    common, whole, preferred = (facts.get(c) for c in (PAID_TO_COMMON, PAID, PAID_TO_PREFERRED))
    declared = _first_of(facts, DIVIDENDS_OF_THE_YEAR)
    if common is not None and whole is not None and declared:
        apart, near = (abs(abs(paid) - declared) for paid in (common, whole))
        if near <= SAME_YEAR * declared < apart:
            common = None
    return _held(
        CashDividendsPaid=whole if common is None else common,
        CommonStockDividendPaid=common,
        PreferredStockDividendPaid=preferred,
    )


def _covers_the_revenue(facts: dict[str, float], columns: dict[str, float]) -> bool:
    """Whether the cost of the goods and services sold is that of all the
    revenue: the filed gross profit says so, or the operating income once the
    operating expenses are off. Costco's is; UnitedHealth's is the drugs it sells
    and no medical cost, which made a gross margin of 89 %."""
    if "CostOfGoodsSold" not in columns:
        return False
    revenue = columns.get("TotalRevenue")
    if revenue is None:
        # what the revenue is worked out of, when it is not filed
        return "GrossProfit" in columns
    if revenue <= 0:
        return False
    margin = revenue - columns["CostOfGoodsSold"]
    if "GrossProfit" in columns:
        return abs(margin - columns["GrossProfit"]) <= COVERING_COST * revenue
    if "OperatingIncome" not in columns:
        return False
    whole, research = OPERATING_EXPENSES
    expenses = facts.get(whole)
    if expenses is None:
        expenses = columns.get("SellingGeneralAndAdministration", 0.0) + facts.get(research, 0.0)
    return abs(margin - expenses - columns["OperatingIncome"]) <= COVERING_COST * revenue


def columns_of(facts: dict[str, float]) -> dict[str, float]:
    """us-gaap concept → value, of one period, as canonical (yfinance-vocabulary)
    columns: the concept listed first in CONCEPT_MAP wins a column."""
    read_from: dict[str, str] = {}
    for concept, (column, _) in CONCEPT_MAP.items():
        if concept in facts:
            read_from.setdefault(column, concept)
    columns = {column: facts[concept] for column, concept in read_from.items()}
    # what its contracts bring a bank (cards, advice) is not its revenue
    partial = read_from.get("TotalRevenue", "RevenueFromContract").startswith("RevenueFromContract")
    if partial and all(concept in facts for concept in BANK_REVENUE):
        columns["TotalRevenue"] = sum(facts[concept] for concept in BANK_REVENUE)
    if COMMON_INCOME in facts:
        columns["NetIncomeCommonStockholders"] = facts[COMMON_INCOME]
    elif PREFERRED_DIVIDENDS in facts and "NetIncome" in columns:
        columns["NetIncomeCommonStockholders"] = columns["NetIncome"] - facts[PREFERRED_DIVIDENDS]
    if OF_OPERATIONS in facts:
        columns["BasicEPS"] = _earned_per_share(facts, columns)
    if (
        "CostOfRevenue" not in columns
        and "CostOfGoodsSold" in columns
        and _covers_the_revenue(facts, columns)
    ):
        columns["CostOfRevenue"] = columns.pop("CostOfGoodsSold")
    return columns | _dividends(facts) | _debt(facts, columns.get("LongTermDebt"), columns.get("CurrentDebt"))


# canonical (yfinance-vocabulary) column → statement type, for frame assembly
STATEMENT_OF = {column: stmt for column, stmt in CONCEPT_MAP.values()} | {
    "NetIncomeCommonStockholders": "income",
    "CommonStockDividendPaid": "cashflow",
    "PreferredStockDividendPaid": "cashflow",
    "TotalDebt": "balance",
    "DebtUnsettled": "balance",
}


def parser_revision(path) -> int:
    """The revision of the parser that a raw file was written with."""
    import pyarrow.parquet as pq

    if REVISION_COLUMN not in pq.read_schema(path).names:
        return 1
    return int(pq.read_table(path, columns=[REVISION_COLUMN])[REVISION_COLUMN][0].as_py())


def as_read_now(frames: dict[tuple[str, str], pd.DataFrame]) -> dict[tuple[str, str], pd.DataFrame]:
    """The raw frames without the figures of a former parser that this one might
    not have read: a cost that is not that of all the revenue on what the statement
    itself says, and the sum of the two sides of a debt that may leave some out."""
    return {key: _read_again(frame) for key, frame in frames.items()}


def _known(row: dict) -> dict:
    return {column: value for column, value in row.items() if pd.notna(value)}


def _read_again(frame: pd.DataFrame) -> pd.DataFrame:
    if REVISION_COLUMN in frame or frame.empty:
        return frame
    out = frame.copy()
    if "CostOfRevenue" in out:
        out["CostOfRevenue"] = [
            row["CostOfRevenue"] if _covers_the_revenue({}, row) else float("nan")
            for row in map(_known, out.assign(CostOfGoodsSold=out["CostOfRevenue"]).to_dict("records"))
        ]
    if {"LongTermDebt", "CurrentDebt"} & set(out.columns):
        out = out.assign(DebtUnsettled=1.0)
    return out


SHARE_COLUMNS = {"BasicAverageShares", "OrdinarySharesNumber"}
# in dollars per share, whose unit the two files of the SEC do not write alike
PER_SHARE_COLUMNS = {"BasicEPS"}
# no listed company has fewer shares: such a value is a filer's scale error
# (MCD and SR tag MILLIONS as units from 2021 — 713.4 shares, a $168 k market
# cap and a P/E of 0.00002 that passed classic-value); dropped at the source
MIN_PLAUSIBLE_SHARES = 10_000


def plausible_shares(column: str, value: float) -> bool:
    return column not in SHARE_COLUMNS or value >= MIN_PLAUSIBLE_SHARES


def _quarter_duration(start: str, end: str) -> bool:
    try:
        days = (date.fromisoformat(end) - date.fromisoformat(start)).days
    except ValueError:
        return False
    return QUARTER_DAYS[0] <= days <= QUARTER_DAYS[1]


def facts_to_frames(companyfacts: dict[str, Any]) -> dict[tuple[str, str], pd.DataFrame]:
    """companyfacts JSON → raw frames keyed by (statement_type, freq).

    Annual: forms 10-K/20-F/40-F with fp=FY (duration facts must span a full
    fiscal year) → (statement, 'annual'). Quarterly: DISCRETE 70–100-day
    durations from 10-Qs — plus the Q4 durations re-reported inside 10-Ks —
    for income/cashflow concepts only (balance is point-in-time and the TTM
    excludes it) → (statement, 'quarterly'). YTD durations are dropped, never
    differenced: an issuer reporting only year-to-date keeps honest NaN.
    Conservative by design, the ESEF rule: an audited number we are not sure
    about is a number we do not take. The latest-filed value wins per period,
    an amended report ("10-K/A") included;
    the period label is the END date ("2024-09-28"), which align_periods
    matches to yfinance's dated periods.
    """
    gaap = companyfacts.get("facts", {}).get("us-gaap", {})
    # sink[period][concept] = (filed, value)
    values: dict[str, dict[str, tuple[str, float]]] = {}
    values_q: dict[str, dict[str, tuple[str, float]]] = {}
    # an amendment also restates the balance at quarter ends: those are not
    # fiscal years, and each would push a real one out of MAX_FISCAL_YEARS
    fiscal_ends: set[str] = set()

    def record(
        sink: dict[str, dict[str, tuple[str, float]]], period: str, concept: str, filed: str, value: float
    ) -> None:
        current = sink.setdefault(period, {}).get(concept)
        if current is None or filed >= current[0]:
            sink[period][concept] = (filed, value)

    for concept, statement_type in CONCEPT_STATEMENTS.items():
        column = CONCEPT_MAP.get(concept, ("",))[0]
        units = gaap.get(concept, {}).get("units", {})
        unit_key = (
            "shares" if column in SHARE_COLUMNS else "USD/shares" if column in PER_SHARE_COLUMNS else "USD"
        )
        for entry in units.get(unit_key, []):
            period = entry.get("end")
            if not period:
                continue
            try:
                value = float(entry["val"])
            except (KeyError, TypeError, ValueError):
                continue
            if not plausible_shares(column, value):
                continue
            if concept in NEGATED_CONCEPTS:
                value = -value
            filed = str(entry.get("filed", ""))
            start = entry.get("start")
            filed_as = str(entry.get("form") or "")
            form = filed_as.removesuffix("/A")
            if (
                form in ANNUAL_FORMS
                and entry.get("fp") == "FY"
                and (start is None or _full_year(start, period))
            ):
                record(values, period, concept, filed, value)
                if concept in CONCEPT_MAP and (form == filed_as or start is not None):
                    fiscal_ends.add(period)
            if (
                statement_type in ("income", "cashflow")
                and form in QUARTERLY_FORMS
                and start is not None
                and _quarter_duration(start, period)
            ):
                record(values_q, period, concept, filed, value)

    frames: dict[tuple[str, str], pd.DataFrame] = {}

    def assemble(
        sink: dict[str, dict[str, tuple[str, float]]],
        freq: str,
        statements: tuple[str, ...],
        keep: int,
    ) -> None:
        periods = sorted(sink if freq == "quarterly" else fiscal_ends)[-keep:]
        held = {
            period: columns_of({concept: value for concept, (_, value) in sink[period].items()})
            for period in periods
        }
        for statement_type in statements:
            columns = [c for c, s in STATEMENT_OF.items() if s == statement_type]
            rows = []
            for period in periods:
                row: dict[str, Any] = {"period": period}
                row.update({c: held[period][c] for c in columns if c in held[period]})
                if len(row) > 1:
                    rows.append(row)
            if rows:
                frames[(statement_type, freq)] = pd.DataFrame(rows)

    assemble(values, "annual", ("income", "balance", "cashflow"), MAX_FISCAL_YEARS)
    assemble(values_q, "quarterly", ("income", "cashflow"), MAX_QUARTERS)
    return frames


def iter_bulk_companyfacts(zip_path, ciks: set[int]):
    """Yield (cik, companyfacts) for the wanted CIKs from the bulk archive.

    Members are named CIK##########.json; anything unparseable is skipped —
    one broken filing must never sink a 10k-issuer sweep.
    """
    import json
    import zipfile
    import zlib

    with zipfile.ZipFile(zip_path) as archive:
        for name in archive.namelist():
            cik = _member_cik(name)
            if cik not in ciks:
                continue
            try:
                with archive.open(name) as handle:
                    yield cik, json.load(handle)
            except (json.JSONDecodeError, OSError, zipfile.BadZipFile, zlib.error, EOFError) as exc:
                log.warning("edgar bulk: skipping %s: %s", name, exc)


def bulk_ciks(zip_path) -> set[int]:
    """Every CIK the bulk archive has a document for, readable or not."""
    import zipfile

    with zipfile.ZipFile(zip_path) as archive:
        return {cik for cik in map(_member_cik, archive.namelist()) if cik is not None}


def _member_cik(name: str) -> int | None:
    match = re.fullmatch(r"(?:.*/)?CIK(\d+)\.json", name)
    return int(match[1]) if match else None


def resolve_ciks(companies: list[dict], tickers: dict[str, int]) -> tuple[dict[str, int], list[str]]:
    """symbol→CIK for listings whose ticker appears in the SEC directory;
    plus unmatched symbols — counted, never errored (the ESEF AC-4 pattern).
    The SEC directory uses dash-form tickers (BRK-B), matching the universe.
    """
    resolved: dict[str, int] = {}
    unmatched: list[str] = []
    for company in companies:
        symbol = company["symbol"]
        cik = tickers.get(str(symbol).strip().upper())
        if cik is not None:
            resolved[symbol] = cik
        else:
            unmatched.append(symbol)
    return resolved, unmatched


def is_ticker_directory(payload) -> bool:
    """{"0": {"ticker": "AAPL", "cik_str": 320193, …}, …}"""
    entries = payload.values() if isinstance(payload, dict) else ()
    return all(isinstance(entry, dict) for entry in entries) and any(
        {"ticker", "cik_str"} <= entry.keys() for entry in entries
    )


class EdgarClient:
    """Thin network client — kept separate so tests inject fixtures.

    Sends the declared User-Agent on every request (SEC fair-access) and
    paces itself with a dedicated 5 req/s bucket.
    """

    def __init__(self, http=None, user_agent: str | None = None, cache_dir=None) -> None:
        from crible import config

        self._cache_dir = cache_dir
        self._owned = http is None
        if http is None:
            import httpx

            http = httpx.Client(timeout=30, follow_redirects=True)
        self._http = http
        self._headers = {"User-Agent": user_agent or config.sec_user_agent()}
        self._bucket = TokenBucket(capacity=5, window_seconds=1)

    def _get_json(self, url: str) -> dict:
        while not self._bucket.try_acquire():
            time.sleep(max(self._bucket.seconds_until_available(), 0.05))
        response = self._http.get(url, headers=self._headers)
        response.raise_for_status()
        return response.json()

    def company_tickers(self) -> dict[str, int]:
        """{ticker: cik} from the SEC's directory (dash-form tickers). With a
        ``cache_dir`` the directory is mirrored and re-downloaded at most
        daily — the ingest loop asks for it every cycle."""
        try:
            payload = self._tickers_payload(COMPANY_TICKERS_URL, self._headers)
        except Exception as exc:  # noqa: BLE001 — classify: only a refusal falls back
            if getattr(getattr(exc, "response", None), "status_code", None) != 403 and "403" not in str(exc):
                raise
            log.warning(
                "SEC refused company_tickers.json for User-Agent %r (set CRIBLE_SEC_USER_AGENT to"
                " 'name contact@address') — using the defeatbeta mirror of the same directory",
                self._headers["User-Agent"],
            )
            payload = self._tickers_payload(COMPANY_TICKERS_MIRROR_URL, {})
        return {
            str(entry["ticker"]).strip().upper(): int(entry["cik_str"])
            for entry in payload.values()
            if entry.get("ticker") and entry.get("cik_str") is not None
        }

    def _tickers_payload(self, url: str, headers: dict) -> dict:
        if self._cache_dir is None:
            response = self._http.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        import json

        from crible.ingest.mirror import fetch_if_stale

        name = "company_tickers.json" if url == COMPANY_TICKERS_URL else "company_tickers-mirror.json"
        mirrored = fetch_if_stale(
            self._cache_dir,
            "sec",
            name,
            url,
            http=self._http,
            headers=headers,
            max_age_seconds=TICKERS_MAX_AGE,
            expects=is_ticker_directory,
        )
        return json.loads(mirrored.path.read_text())

    def companyfacts(self, cik: int) -> dict:
        return self._get_json(COMPANYFACTS_URL.format(cik=int(cik)))

    def download_bulk(self, dest) -> None:
        """Stream companyfacts.zip (~1.4 GB) to dest — temp-then-rename, and
        never past ``MAX_BULK_BYTES``."""
        from pathlib import Path

        from crible.ingest.mirror import unusable

        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".zip.tmp")
        try:
            with self._http.stream("GET", COMPANYFACTS_BULK_URL, headers=self._headers) as response:
                response.raise_for_status()
                written = 0
                with open(tmp, "wb") as out:
                    for chunk in response.iter_bytes(1 << 20):
                        written += len(chunk)
                        if written > MAX_BULK_BYTES:
                            raise RuntimeError(
                                f"companyfacts.zip is larger than {MAX_BULK_BYTES} bytes — refusing it"
                            )
                        out.write(chunk)
            problem = unusable(tmp, dest.name)
            if problem:
                raise RuntimeError(f"companyfacts.zip: {problem}")
            tmp.rename(dest)
        except BaseException:
            tmp.unlink(missing_ok=True)  # never leave ~1.4 GB of partial behind
            raise

    def close(self) -> None:
        """Close the HTTP client this instance created (an injected one is the
        caller's to close)."""
        if self._owned:
            self._http.close()
