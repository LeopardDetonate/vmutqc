"""Normalized round-trip cost scenarios for fixed-holdout return research."""

from dataclasses import dataclass
from math import fsum, isfinite


@dataclass(frozen=True, slots=True)
class RoundTripCosts:
    """One-way cost assumptions in basis points of traded notional."""

    asset_bps: int
    benchmark_bps: int

    def __post_init__(self) -> None:
        for cost in (self.asset_bps, self.benchmark_bps):
            if type(cost) is not int or not 0 <= cost < 10_000:
                raise ValueError("Require whole basis points between 0 and 9999 per side")

    def design(
        self, *, selection: str = "asset_if_ridge_spread_positive_else_benchmark"
    ) -> dict[str, object]:
        return {
            "method": "independent_index_round_trips_v1",
            "selection": selection,
            "asset_one_way_bps": self.asset_bps,
            "benchmark_one_way_bps": self.benchmark_bps,
        }


def _round_trip(gross_return: float, bps: int) -> tuple[float, float]:
    rate = bps / 10_000
    entry_notional = 1 / (1 + rate)
    exit_notional = entry_notional * (1 + gross_return)
    net_return = exit_notional * (1 - rate) - 1
    turnover = entry_notional + exit_notional
    if not isfinite(net_return) or not isfinite(turnover):
        raise ValueError("Nonfinite round-trip result")
    return net_return, turnover


def compare_round_trips(
    costs: RoundTripCosts,
    *,
    select_asset: bool,
    asset_return: float,
    benchmark_return: float,
) -> dict[str, float]:
    benchmark_net, benchmark_turnover = _round_trip(benchmark_return, costs.benchmark_bps)
    strategy_net, strategy_turnover = (
        _round_trip(asset_return, costs.asset_bps)
        if select_asset
        else (benchmark_net, benchmark_turnover)
    )
    return {
        "strategy_net_return": strategy_net,
        "benchmark_net_return": benchmark_net,
        "net_excess_return": strategy_net - benchmark_net,
        "strategy_turnover": strategy_turnover,
        "benchmark_turnover": benchmark_turnover,
    }


def holdout_economics(
    costs: RoundTripCosts, rows: list[dict[str, object]], *, fitted: bool
) -> dict[str, object]:
    diagnostics: list[dict[str, object]] = []
    net_excess: list[float] = []
    for row in rows:
        prediction = row["momentum_model_prediction"]
        asset_return, benchmark_return = row["asset_return"], row["benchmark_return"]
        detail: dict[str, object] = {
            "decision_at": row["decision_at"],
            "selected_leg": None,
            "status": "missing_prediction",
        }
        diagnostics.append(detail)
        if not isinstance(prediction, float):
            continue
        select_asset = prediction > 0
        detail.update(
            selected_leg="asset" if select_asset else "benchmark",
            status="missing_label",
        )
        if not isinstance(asset_return, float) or not isinstance(benchmark_return, float):
            continue
        paired = compare_round_trips(
            costs,
            select_asset=select_asset,
            asset_return=asset_return,
            benchmark_return=benchmark_return,
        )
        net_excess.append(paired["net_excess_return"])
        detail.update(paired, status="scored")

    status = "insufficient_training"
    if fitted:
        status = "scored" if len(net_excess) == len(rows) else "incomplete_holdout"
    return {
        **costs.design(),
        "status": status,
        "planned_holdout_rows": len(rows),
        "scored_rows": len(net_excess),
        "mean_net_excess_return": (
            fsum(value / len(net_excess) for value in net_excess) if status == "scored" else None
        ),
        "rows": diagnostics,
    }
