# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
import json
from datetime import date
from decimal import Decimal

import pytest

from quant_platform.data.company_facts import parse_company_facts


def payload(rows, *, cik=123, concept="NetIncomeLoss"):
    return json.dumps(
        {
            "cik": cik,
            "facts": {
                "us-gaap": {
                    concept: {
                        "units": {"USD": rows, "CAD": rows[:1], "shares": rows},
                    }
                }
            },
        }
    ).encode()


def fact(**changes):
    return {
        "start": "2026-01-01",
        "end": "2026-03-31",
        "val": 100_000_000,
        "accn": "0000000123-26-000001",
        "form": "10-Q",
        "filed": "2026-04-30",
    } | changes


def test_exact_period_units_and_latest_revisions():
    rows = [
        fact(),
        fact(val=120_000_000, filed="2026-05-10", form="10-Q/A"),
        fact(start="2025-10-01", val=150_000_000),
        fact(val=True),
        fact(filed="2027-01-01"),
        fact(form="8-K"),
    ]
    results = parse_company_facts(payload(rows), 123, date(2026, 6, 1))
    values = {(r.currency, r.start): r for r in results}
    usd = values["USD", date(2026, 1, 1)]
    assert usd.value == Decimal(120_000_000) and usd.end == date(2026, 4, 1)
    assert usd.form == "10-Q/A"
    assert values["CAD", date(2026, 1, 1)].value == Decimal(100_000_000)
    assert values["USD", date(2025, 10, 1)].value == Decimal(150_000_000)
    assert len(results) == 3


def test_conflicting_latest_date_abstains_without_old_fallback():
    rows = [fact(), fact(val=2, filed="2026-05-01"), fact(val=3, filed="2026-05-01")]
    assert {r.currency for r in parse_company_facts(payload(rows), 123, date(2026, 6, 1))} == {
        "CAD",
    }


def test_issuer_identity_and_instant_concepts():
    with pytest.raises(ValueError, match="identity"):
        parse_company_facts(payload([fact()], cik=124), 123, date(2026, 6, 1))
    instant = fact()
    instant.pop("start")
    rows = parse_company_facts(payload([instant, fact()], concept="Assets"), 123, date(2026, 6, 1))
    assert len(rows) == 2 and all(r.start == date(2026, 3, 31) for r in rows)
    assert all(r.end == date(2026, 4, 1) and r.metric == "total_assets" for r in rows)
    assert (
        parse_company_facts(payload([fact()], concept="SalesRevenueNet"), 123, date(2026, 6, 1))
        == []
    )


def test_reported_revenues_remain_separate_exact_concepts():
    raw = {
        "cik": 123,
        "facts": {
            "us-gaap": {
                "Revenues": {"units": {"USD": [fact(val=150_000_000)]}},
                "RevenueFromContractWithCustomerExcludingAssessedTax": {
                    "units": {"USD": [fact(val=100_000_000)]}
                },
            }
        },
    }
    rows = parse_company_facts(json.dumps(raw).encode(), 123, date(2026, 6, 1))
    assert {row.metric: row.value for row in rows} == {
        "reported_revenues": Decimal(150_000_000),
        "revenue_contract_ex_tax": Decimal(100_000_000),
    }
    raw["facts"]["us-gaap"]["Revenues"]["units"]["USD"].append(fact(val=160_000_000))
    rows = parse_company_facts(json.dumps(raw).encode(), 123, date(2026, 6, 1))
    assert [row.metric for row in rows] == ["revenue_contract_ex_tax"]
