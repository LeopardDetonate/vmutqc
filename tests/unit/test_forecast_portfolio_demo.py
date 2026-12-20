# free signals: https://194-242-56-10.sslip.io/m/gh
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from quant_platform.portfolio_demo import SyntheticForecast, forecast_payoff, main

CAPTURE = datetime(2026, 1, 5, tzinfo=UTC)
EXPIRY = CAPTURE + timedelta(days=2)
FORECAST = SyntheticForecast("fixture", CAPTURE, EXPIRY, Decimal("0.9"), Decimal("0.7"))


def test_cutoff_and_strict_payoff_hurdle() -> None:
    assert forecast_payoff(None, CAPTURE, conservative=True) == (None, "missing")
    assert forecast_payoff(FORECAST, CAPTURE - timedelta(microseconds=1), conservative=True) == (
        None,
        "not yet captured",
    )
    assert forecast_payoff(FORECAST, CAPTURE, conservative=True) == (
        Decimal(300),
        "below or at hurdle",
    )
    assert forecast_payoff(FORECAST, CAPTURE, conservative=False) == (Decimal(500), "selected")
    assert forecast_payoff(FORECAST, EXPIRY, conservative=False) == (None, "expired")


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-0.01", "1.01"])
def test_invalid_probability_fails_closed(value: str) -> None:
    with pytest.raises(ValueError, match="probability"):
        replace(FORECAST, weighted_probability=Decimal(value))


def test_invalid_forecast_windows_fail_closed() -> None:
    with pytest.raises(ValueError, match="window"):
        replace(FORECAST, expires_at=CAPTURE)
    with pytest.raises(ValueError, match="window"):
        replace(FORECAST, captured_at=CAPTURE.replace(tzinfo=None))


def test_cli_links_proposals_to_later_fills_and_costed_equity(monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "argv", ["portfolio_demo", "--forecast-scenarios"])
    main()
    raw = capsys.readouterr().out
    main()
    assert capsys.readouterr().out == raw
    report = json.loads(raw)
    assert report["synthetic"] is True
    second = report["forecasts"][1]
    conservative = report["conservative"]
    baseline = report["equal_probability_baseline"]
    rows = [row for row in conservative["decisions"] if row["listing_id"] == second["listing_id"]]
    assert rows[0]["reason"] == "not yet captured"
    assert rows[0]["forecast_id"] is None
    assert rows[1]["forecast_id"] == second["id"]
    assert Decimal(rows[1]["expected_payoff_bps"]) == 200
    assert rows[1]["target_quantity"] == "0"
    assert rows[4]["reason"] == "expired"
    for result, final_cash, fills in (
        (conservative, Decimal("24987.10"), 2),
        (baseline, Decimal("25005.30"), 4),
    ):
        attempts = result["attempts"]
        assert all(
            attempt["status"] == "filled" and attempt["at"] > attempt["decision_at"]
            for attempt in attempts
        )
        quantities = [
            Decimal(fill["quantity"]) for attempt in attempts for fill in attempt["fills"]
        ]
        assert quantities.count(10) == quantities.count(-10) == fills // 2
        assert len(quantities) == fills
        for attempt in attempts:
            active_ids = {
                row["forecast_id"]
                for row in result["decisions"]
                if row["at"] == attempt["decision_at"] and row["forecast_id"] is not None
            }
            if active_ids:
                deadline = min(
                    forecast["expires_at"]
                    for forecast in report["forecasts"]
                    if forecast["id"] in active_ids
                )
                assert attempt["proposal_expires_at"] == deadline
                assert attempt["at"] < deadline
            else:
                assert "proposal_expires_at" not in attempt
            targets = {
                row["listing_id"]: row["target_quantity"]
                for row in result["decisions"]
                if row["at"] == attempt["decision_at"]
            }
            assert attempt["target_quantities"] == targets
        assert result["points"][-1]["quantities"] == {}
        assert Decimal(result["points"][-1]["equity"]) == final_cash
        assert result["pending"] is False


@pytest.mark.parametrize(
    ("flag", "status"),
    [("--max-position-bps", "risk limits"), ("--prior-volume-bps", "prior volume cap")],
)
def test_cli_proposals_cannot_bypass_independent_limits(monkeypatch, capsys, flag, status) -> None:
    monkeypatch.setattr(sys, "argv", ["portfolio_demo", "--forecast-scenarios", flag, "1"])
    main()
    report = json.loads(capsys.readouterr().out)
    for name in ("conservative", "equal_probability_baseline"):
        result = report[name]
        assert any(row["reason"] == "selected" for row in result["decisions"])
        assert result["attempts"]
        assert {attempt["status"] for attempt in result["attempts"]} == {status}
        assert all(not attempt["fills"] for attempt in result["attempts"])
        assert all(Decimal(point["equity"]) == 25000 for point in result["points"])
