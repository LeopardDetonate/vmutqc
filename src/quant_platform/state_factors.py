# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Separate scoped state claims, independent labels and retrospective errors.

This is a research baseline, not a deployed/trained aggregation or pricing model.
All timestamps describe actual knowledge. A target period is never a receipt time.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite
from statistics import median
from typing import Literal

from quant_platform.domain.market_data import utc_timestamp
from quant_platform.factor_definitions import DEFAULTS

Scope = Literal["global", "industry", "company"]
Timing = Literal["past", "present", "future", "unknown"]
LabelKind = Literal["objective", "crowd_proxy"]
RUBRIC_VERSION = "scoped-state-v1"

# Small families of features, not a Cartesian product of possible values.
# Raw measures and ordinal assessments are kept in separate units and targets.
GLOBAL_FACTORS = {
    "growth": "Real GDP growth, industrial production and leading demand indicators.",
    "inflation": "CPI/core inflation and inflation expectations; report rate and change.",
    "labour": "Unemployment, employment growth, vacancies and wage growth.",
    "monetary_conditions": "Policy rate, real rates and yield-curve slopes.",
    "credit_liquidity": "Credit spreads, lending standards and market liquidity.",
    "trade_input_costs": "Trade volumes, FX and commodity prices; region and units explicit.",
}
INDUSTRY_FACTORS = {
    "demand_growth": "Industry volume, orders, revenue and end-market growth.",
    "competition": "Concentration, market shares, pricing and entry barriers.",
    "capacity_costs": "Utilization, inventories, input costs and supply constraints.",
    "innovation": "Adoption, substitution and technical capability changes.",
    "regulation": "Material policy changes, compliance costs and regulatory risk.",
    "industry_profitability": "Peer median margins and capital returns, with dispersion.",
}


def state_rubric(company: dict[str, str] | None = None) -> dict[Scope, dict[str, str]]:
    return {
        "global": GLOBAL_FACTORS.copy(),
        "industry": INDUSTRY_FACTORS.copy(),
        "company": (company if company is not None else DEFAULTS).copy(),
    }


@dataclass(frozen=True, slots=True)
class StateKey:
    scope: Scope
    entity: str
    factor: str
    metric: str
    period_start: date
    period_end: date  # exclusive
    unit: str
    rubric: str = RUBRIC_VERSION

    def __post_init__(self) -> None:
        if self.scope not in ("global", "industry", "company"):
            raise ValueError("Invalid state scope")
        if not all(
            x.strip() for x in (self.entity, self.factor, self.metric, self.unit, self.rubric)
        ):
            raise ValueError("State entity, factor, units and rubric must be explicit")
        if self.period_end <= self.period_start:
            raise ValueError("State period must have positive duration")


def temporal_role(key: StateKey, authored_at: datetime | None) -> Timing:
    """Relationship to verified author timestamp, not the time the scraper ran."""
    if authored_at is None:
        return "unknown"
    day = utc_timestamp(authored_at).date()
    if day < key.period_start:
        return "future"
    if day >= key.period_end:
        return "past"
    return "present"


def _validate_value(key: StateKey, value: float) -> None:
    if type(value) not in (float, int) or not isfinite(value):
        raise ValueError("State value must be a finite number")
    if key.unit == "ordinal_-2_2" and not -2 <= value <= 2:
        raise ValueError("Ordinal estimate outside -2 to +2")


@dataclass(frozen=True, slots=True)
class StateClaim:
    key: StateKey
    source: str  # verified namespaced public account or publisher identity
    group: str  # independent ownership / reporting cluster
    evidence_cluster: str  # common story/repost/underlying evidence cluster
    evidence_id: str
    value: float
    known_at: datetime
    authored_at: datetime | None = None  # only externally verified publication timestamp

    def __post_init__(self) -> None:
        _validate_value(self.key, self.value)
        if not all(
            x.strip() for x in (self.source, self.group, self.evidence_cluster, self.evidence_id)
        ):
            raise ValueError("Verified source, group and evidence identity are required")
        object.__setattr__(self, "known_at", utc_timestamp(self.known_at))
        if self.authored_at is not None:
            authored = utc_timestamp(self.authored_at)
            if authored > self.known_at:
                raise ValueError("Author timestamp cannot follow receipt")
            object.__setattr__(self, "authored_at", authored)


@dataclass(frozen=True, slots=True)
class ObjectiveObservation:
    key: StateKey
    value: float
    known_at: datetime
    evidence_id: str
    source: str
    group: str
    evidence_cluster: str

    def __post_init__(self) -> None:
        _validate_value(self.key, self.value)
        if not all(
            x.strip() for x in (self.source, self.group, self.evidence_cluster, self.evidence_id)
        ):
            raise ValueError("Objective source and evidence provenance required")
        object.__setattr__(self, "known_at", utc_timestamp(self.known_at))


@dataclass(frozen=True, slots=True)
class StateLabel:
    key: StateKey
    kind: LabelKind
    value: float
    known_at: datetime  # actual evaluation cutoff, not backdated to period
    freeze_at: datetime  # predeclared end of label collection window
    contributors: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    spread: float  # range of independent contributors in original units
    excluded: tuple[str, str, str, str]  # source, group, cluster, evidence

    def __post_init__(self) -> None:
        _validate_value(self.key, self.value)
        object.__setattr__(self, "known_at", utc_timestamp(self.known_at))
        object.__setattr__(self, "freeze_at", utc_timestamp(self.freeze_at))
        if (
            self.kind not in ("objective", "crowd_proxy")
            or self.known_at < self.freeze_at
            or not self.contributors
            or len(self.contributors) != len(self.evidence_ids)
            or not isfinite(self.spread)
            or self.spread < 0
        ):
            raise ValueError("Invalid state label")


def independent_claims(
    rows: tuple[StateClaim, ...],
    *,
    exclude: StateClaim | None = None,
) -> tuple[StateClaim, ...]:
    """One latest claim per connected reporting group, including indirect duplicates.

    Shared source, ownership, story or evidence IDs join components. Conservative
    transitive grouping prevents a repost through an intermediary counting twice.
    """
    ordered = sorted(rows, key=lambda row: (row.known_at, row.evidence_id), reverse=True)
    if exclude is not None:
        ordered.append(exclude)
    parent = list(range(len(ordered)))
    seen: dict[tuple[str, str], int] = {}

    def root(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for i, row in enumerate(ordered):
        for key in (
            ("source", row.source),
            ("group", row.group),
            ("cluster", row.evidence_cluster),
            ("evidence", row.evidence_id),
        ):
            previous = seen.setdefault(key, i)
            parent[root(i)] = root(previous)
    used: set[int] = set()
    if exclude is not None:
        used.add(root(len(ordered) - 1))
    accepted: list[StateClaim] = []
    for i, row in enumerate(ordered):
        component = root(i)
        if component not in used:
            accepted.append(row)
            used.add(component)
    return tuple(accepted)


@dataclass(frozen=True, slots=True)
class StateEstimate:
    key: StateKey
    as_of: datetime
    median: float
    spread: float
    contributors: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    claims: int


def estimate_state(
    key: StateKey, claims: tuple[StateClaim, ...], as_of: datetime
) -> StateEstimate | None:
    """Unweighted baseline; same target, actual knowledge cutoff, no later labels."""
    cutoff = utc_timestamp(as_of)
    eligible = tuple(row for row in claims if row.key == key and row.known_at <= cutoff)
    accepted = independent_claims(eligible)
    if not accepted:
        return None
    values = [row.value for row in accepted]
    return StateEstimate(
        key,
        cutoff,
        float(median(values)),
        max(values) - min(values),
        tuple(row.source for row in accepted),
        tuple(row.evidence_id for row in accepted),
        len(eligible),
    )


def latest_measurement(
    observations: tuple[ObjectiveObservation, ...],
) -> ObjectiveObservation | None:
    """One authoritative source; conflicting simultaneous revisions must abstain."""
    if not observations:
        return None
    if len({row.key for row in observations}) != 1:
        raise ValueError("Measurements must share the exact state target")
    if len({row.source for row in observations}) != 1:
        raise ValueError("Choose one authoritative measurement source per state metric")
    latest_time = max(row.known_at for row in observations)
    latest = tuple(row for row in observations if row.known_at == latest_time)
    if len({row.value for row in latest}) != 1:
        raise ValueError("Conflicting measurements at the same knowledge timestamp")
    return max(latest, key=lambda row: row.evidence_id)


def resolve_state(
    claim: StateClaim,
    observations: tuple[ObjectiveObservation, ...],
    estimates: tuple[StateClaim, ...],
    *,
    freeze_at: datetime,
    as_of: datetime,
    min_independent: int = 3,
) -> StateLabel | None:
    """Leave-source/cluster-out state label at a fixed, later knowledge vintage.

    Objective labels take precedence. Crowd labels are separate, provisional
    ordinal proxies, never market truth. Use unweighted median rather than the
    reputation being trained. Do not use pre-period or self-referential estimates.
    """
    cutoff = utc_timestamp(as_of)
    freeze = utc_timestamp(freeze_at)
    if freeze.date() < claim.key.period_end or freeze <= claim.known_at:
        raise ValueError("Label freeze must follow target period and claim receipt")
    if not 3 <= min_independent <= 100:
        raise ValueError("Require at least three independent groups")
    if cutoff < freeze:
        return None

    def independent(source: str, group: str, cluster: str, evidence: str) -> bool:
        return (
            source != claim.source
            and group != claim.group
            and cluster != claim.evidence_cluster
            and evidence != claim.evidence_id
        )

    verified = [
        row
        for row in observations
        if row.key == claim.key
        and claim.known_at < row.known_at <= freeze
        and row.known_at.date() >= claim.key.period_end
        and independent(row.source, row.group, row.evidence_cluster, row.evidence_id)
    ]
    excluded = (claim.source, claim.group, claim.evidence_cluster, claim.evidence_id)
    latest = latest_measurement(tuple(verified))
    if latest is not None:
        return StateLabel(
            claim.key,
            "objective",
            latest.value,
            cutoff,
            freeze,
            (latest.source,),
            (latest.evidence_id,),
            0.0,
            excluded,
        )
    if claim.key.unit != "ordinal_-2_2":
        # Quantitative measurements require independently verified units and data.
        return None
    eligible = tuple(
        row
        for row in estimates
        if row.key == claim.key
        and claim.known_at < row.known_at <= freeze
        and row.authored_at is not None
        and row.authored_at.date() >= claim.key.period_end
    )
    accepted = independent_claims(eligible, exclude=claim)
    if len(accepted) < min_independent:
        return None
    values = [row.value for row in accepted]
    return StateLabel(
        claim.key,
        "crowd_proxy",
        float(median(values)),
        cutoff,
        freeze,
        tuple(row.source for row in accepted),
        tuple(row.evidence_id for row in accepted),
        max(values) - min(values),
        excluded,
    )


@dataclass(frozen=True, slots=True)
class StateError:
    source: str
    scope: Scope
    factor: str
    metric: str
    unit: str
    timing: Timing
    label_kind: LabelKind
    absolute_error: float
    signed_error: float
    observed_at: datetime
    lead_days: int | None
    available_lead_days: int


def score_state(claim: StateClaim, label: StateLabel) -> StateError:
    """Score separately by scope, factor, units, timing, horizon and label kind."""
    if claim.key != label.key or claim.known_at >= label.freeze_at:
        raise ValueError("Label does not resolve this state claim")
    if (
        label.known_at < label.freeze_at
        or claim.source in label.contributors
        or claim.evidence_id in label.evidence_ids
        or label.excluded != (claim.source, claim.group, claim.evidence_cluster, claim.evidence_id)
    ):
        raise ValueError("Noncausal or self-referential label")
    error = claim.value - label.value
    authored = claim.authored_at
    lead = (claim.key.period_start - authored.date()).days if authored else None
    return StateError(
        claim.source,
        claim.key.scope,
        claim.key.factor,
        claim.key.metric,
        claim.key.unit,
        temporal_role(claim.key, authored),
        label.kind,
        abs(error),
        error,
        label.known_at,
        lead,
        (claim.key.period_start - claim.known_at.date()).days,
    )


def label_deadline(key: StateKey, delay_days: int) -> date:
    """Research protocols predeclare delay; do not choose it after seeing errors."""
    if not 1 <= delay_days <= 365:
        raise ValueError("Choose a fixed 1–365 day resolution delay")
    return key.period_end + timedelta(days=delay_days)
