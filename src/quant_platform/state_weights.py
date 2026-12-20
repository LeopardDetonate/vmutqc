# free signals: https://194-242-56-10.sslip.io/m/gh
"""Small, deliberately untrained reputation-weighting research baseline."""

from dataclasses import dataclass
from math import isfinite
from statistics import mean, median

from quant_platform.state_factors import StateClaim, StateKey, temporal_role

WEIGHT_METHOD = "objective_mae_shrinkage_v1"
PRIOR_SAMPLES = 10


def lead_band(days: int) -> str:
    if days <= 0:
        return "0 or past"
    if days <= 30:
        return "1-30"
    if days <= 90:
        return "31-90"
    return "91+"


def period_band(key: StateKey) -> str:
    days = (key.period_end - key.period_start).days
    if days == 1:
        return "daily"
    if 28 <= days <= 31:
        return "monthly"
    if 89 <= days <= 92:
        return "quarterly"
    if 365 <= days <= 366:
        return "annual"
    return f"{days}d"


def claim_category(claim: StateClaim) -> tuple[str, str]:
    return (
        temporal_role(claim.key, claim.authored_at),
        lead_band((claim.key.period_start - claim.known_at.date()).days),
    )


@dataclass(frozen=True, slots=True)
class SourceWeight:
    source: str
    samples: int
    mae: float | None
    weight: float


def weights_from_losses(
    sources: tuple[str, ...],
    losses: dict[str, list[float]],
) -> tuple[SourceWeight, ...]:
    """Relative MAE with shrinkage and bounded influence; unknown sources are neutral.

    Inputs must already be causal, comparable, deduplicated objective errors.
    The median of observed source MAEs is an equally source-weighted reference.
    A zero reference or fewer than two observed sources provides no usable scale.
    """
    if len(set(sources)) != len(sources):
        raise ValueError("Expected independent source identities")
    summaries: dict[str, tuple[int, float]] = {}
    for source in sources:
        values = losses.get(source, [])
        if any(not isfinite(value) or value < 0 for value in values):
            raise ValueError("Expected finite nonnegative objective errors")
        if values:
            summaries[source] = (len(values), mean(values))
    reference = median([mae for _, mae in summaries.values()]) if summaries else 0.0
    result: list[SourceWeight] = []
    for source in sources:
        summary = summaries.get(source)
        if summary is None:
            result.append(SourceWeight(source, 0, None, 1.0))
            continue
        count, mae = summary
        weight = 1.0
        if len(summaries) >= 2 and reference > 0:
            # Cap raw influence before shrinkage so one outlier cannot dominate.
            raw = 2.0 if mae == 0 else max(0.5, min(2.0, reference / mae))
            weight = 1.0 + count / (count + PRIOR_SAMPLES) * (raw - 1.0)
        result.append(SourceWeight(source, count, mae, weight))
    return tuple(result)
