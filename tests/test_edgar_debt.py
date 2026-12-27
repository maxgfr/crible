"""What a US company owes and earns, whatever it calls it.

2025 year ends as filed, in millions of dollars. Before, only a filer of both
LongTermDebtNoncurrent and DebtCurrent had a total debt: 299 of the 4,370 that
file some debt."""

from __future__ import annotations

import pandas as pd
import pytest

from crible.compute.canonical import build_canonical
from crible.providers.edgar import columns_of, facts_to_frames
from crible.providers.edgar_fsds import frames_from_fsds


def _debts(**facts: float) -> tuple[float | None, ...]:
    columns = columns_of(facts)
    return tuple(columns.get(name) for name in ("LongTermDebt", "CurrentDebt", "TotalDebt"))


def test_the_long_term_debt_and_its_current_portion() -> None:
    # Lucid and CoreWeave
    assert _debts(LongTermDebtNoncurrent=2047, LongTermDebtCurrent=672, LongTermDebt=2718) == (
        2047,
        672,
        2719,
    )
    assert _debts(LongTermDebtNoncurrent=14665, LongTermDebtCurrent=6708) == (14665, 6708, 21373)
    # NextEra: the notes due in the year, next to what matures of the bonds
    assert _debts(LongTermDebtNoncurrent=89556, LongTermDebtCurrent=4000, CommercialPaper=1455) == (
        89556,
        5455,
        95011,
    )
    # DebtCurrent holds both
    assert _debts(LongTermDebtNoncurrent=100, DebtCurrent=30, LongTermDebtCurrent=20) == (100, 30, 130)
    # CrowdStrike has nothing to repay this year; the zero of a company that files
    # no other line says nothing (BioCryst owes 427)
    assert _debts(LongTermDebtNoncurrent=745) == (745, None, 745)
    assert _debts(LongTermDebtNoncurrent=0) == (0, None, None)


def test_loans_named_one_by_one() -> None:
    # VeriSign, Plug Power, ImmunityBio
    assert _debts(SeniorLongTermNotes=1788, SeniorNotesCurrent=0) == (1788, 0, 1788)
    plug = {"ConvertibleLongTermNotesPayable": 431, "ConvertibleNotesPayableCurrent": 3}
    assert _debts(**plug) == (431, 3, 434)
    assert _debts(SecuredLongTermDebt=325, DebtCurrent=2) == (325, 2, 327)
    # a « LongTermDebt » smaller than them is a part of it (Plug Power in 2023)
    assert _debts(**plug, LongTermDebt=4) == (431, 3, 434)


def test_a_loan_under_two_names_counts_once() -> None:
    # the notes payable of a company with no other are its senior notes, and
    # what is secured or not is the same debt told another way
    assert _debts(LongTermNotesPayable=100, SeniorLongTermNotes=100) == (100, None, 100)
    assert _debts(LongTermNotesAndLoans=100, LongTermNotesPayable=60, LongTermLoansPayable=40)[2] == 100
    assert _debts(ConvertibleDebtNoncurrent=100, ConvertibleLongTermNotesPayable=100)[2] == 100
    assert _debts(SeniorLongTermNotes=60, LongTermLineOfCredit=40, SecuredLongTermDebt=100)[2] == 100
    assert _debts(LongTermDebtNoncurrent=95, LongTermDebtCurrent=5, ShortTermBorrowings=5)[2] == 100
    # two ways that do not tell the same debt: some may be in both, or not
    assert _debts(SeniorLongTermNotes=60, SecuredLongTermDebt=100)[2] is None


def test_a_total_that_includes_the_parts_goes_before_the_part() -> None:
    assert _debts(LongTermDebtNoncurrent=90, LongTermDebt=100) == (90, None, 100)
    # Rocket Lab: 1.7 of loans, and 151 of convertible notes on a line of their own
    assert _debts(LongTermDebtNoncurrent=2, LongTermDebtCurrent=0, LongTermDebt=152) == (2, 0, 152)
    # the two sides are the whole, and a rounded total is not above them
    assert _debts(LongTermDebtNoncurrent=90, LongTermDebtCurrent=10, LongTermDebt=99)[2] == 100


def test_the_total_of_all_the_debt_goes_before_what_is_named_of_it() -> None:
    whole = "DebtLongtermAndShorttermCombinedAmount"
    # RH names a small part of what it owes, PTC and Ventas a total next to its parts
    assert _debts(**{whole: 2399}, SecuredLongTermDebt=15, LoansPayableCurrent=25) == (15, 25, 2399)
    assert _debts(**{whole: 1749}, LongTermDebtCurrent=522, LongTermDebt=1227)[2] == 1749
    assert _debts(**{whole: 12159}, LongTermDebt=12159, CommercialPaper=568)[2] == 12159
    # Super Micro: one loan is larger than it
    assert _debts(**{whole: 4056}, ConvertibleLongTermNotesPayable=4664)[2] is None


def test_a_total_that_was_refused_is_not_worked_out_again() -> None:
    """East West Bank's leases of 36 and its loans of 4 came back as a debt of 40
    next to the 3,000 it owes the Federal Home Loan Bank."""
    held = columns_of(
        {
            "LongTermDebtAndCapitalLeaseObligations": 36,
            "LongTermDebtCurrent": 4,
            "AdvancesFromFederalHomeLoanBanks": 3000,
        }
    )
    filed = pd.DataFrame([{"period": "2025-12-31", **held}])
    assert pd.isna(build_canonical({("balance", "annual"): filed}, "annual")["total_debt"].iloc[0])
    # two parts that nothing contradicts are still added up
    sides = pd.DataFrame([{"period": "2025-12-31", "LongTermDebt": 36.0, "CurrentDebt": 4.0}])
    assert build_canonical({("balance", "annual"): sides}, "annual")["total_debt"].iloc[0] == 40


def test_no_debt_at_all_next_to_a_loan() -> None:
    """A total of nothing, and commercial paper of 50: no total to compare."""
    assert _debts(DebtLongtermAndShorttermCombinedAmount=0.0, CommercialPaper=50.0) == (None, 50.0, None)


def test_a_total_alone() -> None:
    assert _debts(LongTermDebt=13589, ShortTermBorrowings=926) == (None, 926, 14515)  # Fifth Third
    assert _debts(DebtLongtermAndShorttermCombinedAmount=500) == (None, None, 500)
    # short-term borrowings alone are not all of a bank's debt
    assert _debts(ShortTermBorrowings=926) == (None, 926, None)


def test_a_total_smaller_than_one_of_its_parts_is_none() -> None:
    # East West Bank: leases of 36 next to 3,000 of advances
    assert _debts(LongTermDebtAndCapitalLeaseObligations=36, AdvancesFromFederalHomeLoanBanks=3000)[2] is None
    assert _debts(LongTermDebt=44, SeniorNotes=1584)[2] is None


@pytest.mark.parametrize(
    ("facts", "revenue"),
    [
        ({"RevenueFromContractWithCustomerIncludingAssessedTax": 60372}, 60372),  # TJX
        ({"RevenuesNetOfInterestExpense": 70645}, 70645),  # Morgan Stanley
        (
            {
                "RegulatedAndUnregulatedOperatingRevenue": 27412,
                "RevenueFromContractWithCustomerIncludingAssessedTax": 25800,
            },
            27412,  # NextEra
        ),
        ({"InterestIncomeExpenseNet": 6000, "NoninterestIncome": 3017}, 9017),  # Fifth Third
        # a bank's contracts are its cards and its advice
        (
            {
                "InterestIncomeExpenseNet": 6000,
                "NoninterestIncome": 3017,
                "RevenueFromContractWithCustomerExcludingAssessedTax": 1200,
            },
            9017,
        ),
        ({"Revenues": 100, "InterestIncomeExpenseNet": 60, "NoninterestIncome": 30}, 100),
    ],
)
def test_the_revenue(facts: dict[str, float], revenue: float) -> None:
    assert columns_of(facts)["TotalRevenue"] == revenue


@pytest.mark.parametrize(
    ("facts", "covering"),
    [
        # Apple says its gross profit, Costco what it spends to sell and what is left
        ({"Revenues": 416, "CostOfGoodsAndServicesSold": 221, "GrossProfit": 195}, True),
        (
            {
                "Revenues": 275.2,
                "CostOfGoodsAndServicesSold": 239.9,
                "SellingGeneralAndAdministrativeExpense": 25,
                "OperatingIncomeLoss": 10.4,
            },
            True,
        ),
        # UnitedHealth: the drugs it sells; TETRA: the depreciation left out
        ({"Revenues": 447.6, "CostOfGoodsAndServicesSold": 50.7, "OperatingIncomeLoss": 19}, False),
        ({"Revenues": 630.9, "CostOfGoodsAndServicesSold": 433.7, "GrossProfit": 155.9}, False),
        # nothing says so
        ({"Revenues": 62.6, "CostOfGoodsAndServicesSold": 16.1}, False),
        ({"CostOfGoodsAndServicesSold": 16.1}, False),
        # Asure files no revenue: it is the sum of the two
        ({"CostOfGoodsAndServicesSold": 45.6, "GrossProfit": 94.9}, True),
    ],
)
def test_a_cost_of_goods_is_the_cost_of_the_revenue_when_it_covers_it(
    facts: dict[str, float], covering: bool
) -> None:
    columns = columns_of(facts)
    assert ("CostOfRevenue" in columns, "CostOfGoodsSold" in columns) == (covering, not covering)
    assert columns_of(facts | {"CostOfRevenue": 300})["CostOfRevenue"] == 300


def test_both_files_of_the_sec_are_read_the_same_way() -> None:
    tags = {"LongTermDebtNoncurrent": 14665e6, "LongTermDebtCurrent": 6708e6, "Assets": 49e9}

    def fact(value: float) -> dict:
        return {"end": "2025-12-31", "val": value, "form": "10-K", "fp": "FY", "filed": "2026-02-27"}

    gaap = {tag: {"units": {"USD": [fact(value)]}} for tag, value in tags.items()}
    balance = facts_to_frames({"facts": {"us-gaap": gaap}})[("balance", "annual")]
    assert balance[["LongTermDebt", "CurrentDebt", "TotalDebt"]].iloc[0].tolist() == [
        14665e6,
        6708e6,
        21373e6,
    ]

    sub = "adsh\tcik\tform\tfp\tfiled\tperiod\na\t1769628\t10-K\tFY\t20260227\t20251231\n"
    num = "adsh\ttag\tcoreg\tsegments\tddate\tqtrs\tuom\tvalue\n" + "".join(
        f"a\t{tag}\t\t\t20251231\t0\tUSD\t{value}\n" for tag, value in tags.items()
    )
    filed = frames_from_fsds(sub, num, {1769628})[1769628][("balance", "annual")]
    assert filed[balance.columns].iloc[0].tolist() == balance.iloc[0].tolist()


def test_a_debt_at_a_quarter_end_is_no_fiscal_year() -> None:
    def fact(end: str, value: float) -> dict:
        return {"end": end, "val": value, "form": "10-K", "fp": "FY", "filed": "2026-02-27"}

    gaap = {
        "Assets": {"units": {"USD": [fact("2025-12-31", 100.0)]}},
        "NotesPayable": {"units": {"USD": [fact("2025-06-30", 7.0), fact("2025-12-31", 5.0)]}},
    }
    assert facts_to_frames({"facts": {"us-gaap": gaap}})[("balance", "annual")]["period"].tolist() == [
        "2025-12-31"
    ]
