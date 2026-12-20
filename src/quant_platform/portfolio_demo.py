# free signals: https://194-242-56-10.sslip.io/m/gh
"""Deterministic two-listing demonstration; no real market data or ledger writes."""

import argparse
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID

from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money, exact_context
from quant_platform.portfolio_simulation import (
    PortfolioProposal,
    PortfolioRun,
    PortfolioSimulationLimits,
    portfolio_run_report,
    simulate_portfolio,
)
from quant_platform.research import PriceHistory
from quant_platform.risk import RiskLimits
from quant_platform.strategies import threshold_targets

_DATASET = "synthetic:portfolio-v1"
_CURRENCY = Currency("CAD")
_INITIAL_CASH = Money(Decimal(25000), _CURRENCY)
_FEE = Money(Decimal(1), _CURRENCY)
_MAX_WAIT = timedelta(days=4)


def _fixture() -> tuple[list[PriceHistory], dict[ListingId, Listing]]:
    start = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    listings: dict[ListingId, Listing] = {}
    histories: list[PriceHistory] = []
    for index, prices in enumerate(((100, 104, 96, 99, 105, 110), (104, 99, 97, 105, 106, 101))):
        id_ = ListingId(UUID(int=index + 1))
        listings[id_] = Listing(
            id_, InstrumentId(UUID(int=index + 10)), f"DEMO{index + 1}", "XTSE", _CURRENCY
        )
        bars = tuple(
            Bar(
                id_,
                at,
                at + timedelta(hours=6),
                at + timedelta(hours=6),
                float(price),
                float(price),
                float(price),
                float(price),
                1000,
            )
            for day, price in enumerate(prices)
            for at in [start + timedelta(days=day + 2 * (day // 5))]
        )
        histories.append(
            PriceHistory(_DATASET, id_, start, bars[-1].end, bars[-1].available_at, bars)
        )
    return histories, listings


def portfolio_demo(
    quantity: Decimal,
    threshold: Decimal,
    slippage_bps: int,
    *,
    limits: PortfolioSimulationLimits | None = None,
) -> tuple[PortfolioRun, PortfolioRun]:
    if not quantity.is_finite() or not 0 < quantity <= 100:
        raise ValueError("Demo target must be between zero and 100 shares")
    if not threshold.is_finite() or not 0 < threshold <= 1000:
        raise ValueError("Demo threshold must be positive and at most 1000")
    histories, listings = _fixture()
    strategy = simulate_portfolio(
        histories,
        listings,
        lambda bars, _: threshold_targets(bars, quantity, threshold),
        initial_cash=_INITIAL_CASH,
        fee=_FEE,
        slippage_bps=slippage_bps,
        max_wait=_MAX_WAIT,
        limits=limits,
    )
    benchmark = simulate_portfolio(
        histories,
        listings,
        lambda bars, _: dict.fromkeys(bars, quantity),
        initial_cash=_INITIAL_CASH,
        fee=_FEE,
        slippage_bps=slippage_bps,
        max_wait=_MAX_WAIT,
        limits=limits,
    )
    return strategy, benchmark


@dataclass(frozen=True, slots=True)
class SyntheticForecast:
    id: str
    captured_at: datetime
    expires_at: datetime
    equal_probability: Decimal
    weighted_probability: Decimal

    def __post_init__(self) -> None:
        if (
            self.captured_at.utcoffset() is None
            or self.expires_at.utcoffset() is None
            or self.captured_at >= self.expires_at
        ):
            raise ValueError("Invalid synthetic forecast window")
        for probability in (self.equal_probability, self.weighted_probability):
            if not probability.is_finite() or not 0 <= probability <= 1:
                raise ValueError("Invalid synthetic forecast probability")


_UPSIDE_BPS = Decimal(600)
_DOWNSIDE_BPS = Decimal(-400)
_HURDLE_BPS = Decimal(300)


def forecast_payoff(
    forecast: SyntheticForecast | None, at: datetime, *, conservative: bool
) -> tuple[Decimal | None, str]:
    """Evaluate a fixture's binary payoff assumptions at the signal cutoff."""
    if forecast is None:
        return None, "missing"
    if at < forecast.captured_at:
        return None, "not yet captured"
    if at >= forecast.expires_at:
        return None, "expired"
    probability = forecast.equal_probability
    if conservative:
        probability = min(probability, forecast.weighted_probability)
    context = exact_context()
    payoff = context.add(
        _DOWNSIDE_BPS,
        context.multiply(probability, context.subtract(_UPSIDE_BPS, _DOWNSIDE_BPS)),
    )
    return payoff, "selected" if payoff > _HURDLE_BPS else "below or at hurdle"


def forecast_demo(limits: PortfolioSimulationLimits) -> dict[str, object]:
    histories, listings = _fixture()
    first, second = histories
    forecasts = {
        first.listing_id: SyntheticForecast(
            "scenario-a",
            first.bars[0].available_at,
            first.bars[3].available_at,
            Decimal("0.9"),
            Decimal("0.8"),
        ),
        second.listing_id: SyntheticForecast(
            "scenario-b",
            second.bars[1].available_at,
            second.bars[4].available_at,
            Decimal("0.9"),
            Decimal("0.6"),
        ),
    }
    quantity = Decimal(10)
    slippage_bps = 100

    def run(conservative: bool) -> dict[str, object]:
        decisions: list[dict[str, object]] = []

        def target(
            bars: Mapping[ListingId, Bar], _: Mapping[ListingId, Decimal]
        ) -> dict[ListingId, Decimal] | PortfolioProposal:
            at = max(bar.available_at for bar in bars.values())
            targets: dict[ListingId, Decimal] = {}
            deadlines: list[datetime] = []
            for id_ in sorted(bars):
                forecast = forecasts.get(id_)
                payoff, reason = forecast_payoff(forecast, at, conservative=conservative)
                if forecast is not None and payoff is not None:
                    deadlines.append(forecast.expires_at)
                targets[id_] = quantity if reason == "selected" else Decimal(0)
                decisions.append(
                    {
                        "at": at.isoformat(),
                        "listing_id": str(id_),
                        "forecast_id": (
                            forecast.id if forecast is not None and payoff is not None else None
                        ),
                        "expected_payoff_bps": str(payoff) if payoff is not None else None,
                        "target_quantity": str(targets[id_]),
                        "reason": reason,
                    }
                )
            return PortfolioProposal(targets, min(deadlines)) if deadlines else targets

        result = simulate_portfolio(
            histories,
            listings,
            target,
            initial_cash=_INITIAL_CASH,
            fee=_FEE,
            slippage_bps=slippage_bps,
            max_wait=_MAX_WAIT,
            limits=limits,
        )
        return {**portfolio_run_report(result), "decisions": decisions}

    return {
        "method": "synthetic-binary-payoff-portfolio-v1",
        "synthetic": True,
        "dataset": _DATASET,
        "upside_bps": str(_UPSIDE_BPS),
        "downside_bps": str(_DOWNSIDE_BPS),
        "hurdle_bps": str(_HURDLE_BPS),
        "selected_quantity": str(quantity),
        "fee_per_fill": str(_FEE.amount),
        "slippage_bps": slippage_bps,
        "max_wait_days": _MAX_WAIT.days,
        "limits": _limit_report(limits),
        "forecasts": [
            {
                "id": forecast.id,
                "listing_id": str(id_),
                "captured_at": forecast.captured_at.isoformat(),
                "expires_at": forecast.expires_at.isoformat(),
                "equal_probability": str(forecast.equal_probability),
                "weighted_probability": str(forecast.weighted_probability),
            }
            for id_, forecast in sorted(forecasts.items())
        ],
        "conservative": run(True),
        "equal_probability_baseline": run(False),
    }


def _limit_report(limits: PortfolioSimulationLimits) -> dict[str, int]:
    return {
        "max_position_bps": limits.risk.max_position_bps,
        "min_cash_bps": limits.risk.min_cash_bps,
        "prior_volume_bps": limits.prior_volume_bps,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-position-bps", type=int, default=500)
    parser.add_argument("--min-cash-bps", type=int, default=9000)
    parser.add_argument("--prior-volume-bps", type=int, default=100)
    parser.add_argument(
        "--forecast-scenarios",
        action="store_true",
        help="Compare synthetic forecast selection rules",
    )
    args = parser.parse_args()
    try:
        limits = PortfolioSimulationLimits(
            RiskLimits(cast(int, args.max_position_bps), cast(int, args.min_cash_bps)),
            cast(int, args.prior_volume_bps),
        )
    except ValueError as exc:
        parser.error(str(exc))
    if args.forecast_scenarios:
        print(json.dumps(forecast_demo(limits)))
        return
    quantity, threshold, slippage_bps = Decimal(10), Decimal(102), 100
    strategy, benchmark = portfolio_demo(quantity, threshold, slippage_bps, limits=limits)
    print(
        json.dumps(
            {
                "method": "synthetic-aligned-portfolio-risk-v1",
                "synthetic": True,
                "dataset": _DATASET,
                "quantity": str(quantity),
                "threshold": str(threshold),
                "fee_per_fill": str(_FEE.amount),
                "slippage_bps": slippage_bps,
                "max_wait_days": _MAX_WAIT.days,
                "limits": _limit_report(limits),
                "strategy": portfolio_run_report(strategy),
                "benchmark": portfolio_run_report(benchmark),
            }
        )
    )


if __name__ == "__main__":
    main()
