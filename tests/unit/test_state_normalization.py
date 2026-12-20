# free signals: https://194-242-56-10.sslip.io/m/gh
from datetime import UTC, datetime

import pytest

from quant_platform.state_normalization import numeric_candidate, numeric_spans, period_candidate


@pytest.mark.parametrize(
    ("phrase", "start", "end"),
    [
        ("2027", "2027-01-01", "2028-01-01"),
        ("June 2027", "2027-06-01", "2027-07-01"),
        ("2027-12", "2027-12-01", "2028-01-01"),
        ("next month", "2027-01-01", "2027-02-01"),
        ("last year", "2025-01-01", "2026-01-01"),
        ("2028-02-29", "2028-02-29", "2028-03-01"),
        ("calendar Q4 2027", "2027-10-01", "2028-01-01"),
        ("calendar Q1 2027", "2027-01-01", "2027-04-01"),
    ],
)
def test_period_candidates(phrase: str, start: str, end: str) -> None:
    candidate = period_candidate(phrase, datetime(2026, 12, 15, tzinfo=UTC))
    assert candidate is not None
    assert (candidate["start"], candidate["end"]) == (start, end)


def test_ambiguous_periods_and_units_abstain() -> None:
    for phrase in ("next quarter", "2026-00", "2026-13", "next year", "FY 2027", "soon"):
        assert period_candidate(phrase) is None
    for phrase in ("1-2%", "about 5", "several million", "1,000", "up 2%", "1e6"):
        assert numeric_candidate(phrase) is None
    assert numeric_candidate("-2.5 percentage points") == {
        "value": -2.5,
        "unit": "percentage_points",
        "basis": "quoted number; verify metric and meaning",
    }
    assert numeric_candidate("25 bps")["unit"] == "basis_points"
    assert numeric_candidate("5%")["unit"] == "percent"


def test_explicit_money_and_calendar_only() -> None:
    usd = numeric_candidate("USD 1.25 billion")
    cad = numeric_candidate("CAD -30 million")
    assert usd is not None and usd["value"] == 1250 and usd["unit"] == "usd_millions"
    assert cad is not None and cad["value"] == -30 and cad["unit"] == "cad_millions"
    for value in ("$90 million", "90 million", "EUR 90 million", "USD 1-2 million"):
        assert numeric_candidate(value) is None
    for period in ("2027-02-29", "Q1 2027", "fiscal Q1 2027", "calendar Q5 2027"):
        assert period_candidate(period) is None
    assert numeric_spans("Costs CAD 5 million, revenue USD 2 billion; 5% growth") == [
        "CAD 5 million",
        "USD 2 billion",
        "5%",
    ]


def test_identity_candidates_are_literal_and_abstain_on_multiple_regions() -> None:
    from quant_platform.state_normalization import identity_candidates

    assert identity_candidates("Economists expect Japan GDP to grow", "global", "Japan GDP") == {
        "region": "Japan",
        "reporting_prefix": "Economists",
    }
    assert identity_candidates("Canada expects inflation to fall", "global", "Canada") == {
        "region": "Canada",
    }
    assert identity_candidates("Rates in Canada and the US", "global", "rates") == {}
    assert identity_candidates("It affects us all", "global", "rates") == {}
    assert identity_candidates("Canada Software reports growth", "company", "Canada Software") == {}
    assert identity_candidates("Central bank reports UK lending improved", "global", "UK") == {
        "region": "UK",
        "reporting_prefix": "Central bank",
    }
