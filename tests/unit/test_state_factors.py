# free signals: https://194-242-56-10.sslip.io/m/gh
"""Retrospective labels are independent, bounded and never backdated."""

from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from quant_platform.state_factors import (
    ObjectiveObservation,
    StateClaim,
    StateKey,
    estimate_state,
    resolve_state,
    score_state,
)


def day(month: int, day_: int) -> datetime:
    return datetime(2026, month, day_, tzinfo=UTC)


KEY = StateKey(
    "company",
    "issuer",
    "customer_satisfaction",
    "rating",
    date(2026, 6, 1),
    date(2026, 7, 1),
    "ordinal_-2_2",
)


def claim(
    source: str, value: float, known: datetime, *, group: str = "", cluster: str = ""
) -> StateClaim:
    return StateClaim(
        KEY,
        source,
        group or source,
        cluster or source,
        source + known.isoformat(),
        value,
        known,
        known,
    )


def test_independent_crowd_proxy_and_fixed_vintage() -> None:
    original = claim("a", 2, day(5, 1))
    estimates = (
        claim("b", -1, day(7, 1)),
        claim("c", 0, day(7, 2)),
        claim("d", 1, day(7, 3)),
        claim("a", 2, day(7, 4)),
        claim("e", 2, day(7, 5), group="a"),
        claim("f", 2, day(7, 6), cluster="a"),
        claim("g", 2, day(8, 2)),
        claim("h", 2, day(6, 20)),
        claim("i", 2, day(7, 1), cluster="d"),
    )
    freeze = day(8, 1)
    assert resolve_state(original, (), estimates, freeze_at=freeze, as_of=day(7, 31)) is None
    label = resolve_state(original, (), estimates, freeze_at=freeze, as_of=day(8, 3))
    assert label is not None
    assert label.kind == "crowd_proxy" and label.value == 0 and label.spread == 2
    assert set(label.contributors) == {"b", "c", "d"}
    error = score_state(original, label)
    assert error.absolute_error == 2 and error.timing == "future"
    assert error.observed_at == day(8, 3) and error.lead_days == 31
    assert resolve_state(original, (), estimates[:2], freeze_at=freeze, as_of=freeze) is None
    with pytest.raises(ValueError):
        score_state(replace(original, evidence_id="different"), label)


def test_objective_revision_and_units() -> None:
    key = replace(KEY, unit="percentage_points", metric="retention")
    original = replace(claim("a", 1, day(5, 1)), key=key, value=91)
    rows = tuple(
        ObjectiveObservation(key, value, known, str(value), "official", "official", str(value))
        for value, known in ((90, day(7, 1)), (92, day(7, 15)), (95, day(8, 2)))
    )
    freeze = day(8, 1)
    label = resolve_state(original, rows, (), freeze_at=freeze, as_of=day(8, 3))
    assert label is not None and label.kind == "objective" and label.value == 92
    assert score_state(original, label).signed_error == -1
    assert resolve_state(original, (), (), freeze_at=freeze, as_of=freeze) is None
    with pytest.raises(ValueError):
        resolve_state(original, (), (), freeze_at=day(6, 1), as_of=freeze)


def test_transitive_independence_and_causal_baseline() -> None:
    # The middle claim bridges two sources via ownership and the underlying story.
    rows = (
        claim("a", -2, day(5, 1), group="owner", cluster="story-a"),
        claim("b", 2, day(5, 2), group="owner", cluster="story-b"),
        claim("c", 1, day(5, 3), group="other", cluster="story-b"),
        claim("d", -1, day(5, 4)),
        claim("e", 2, day(6, 1)),
    )
    estimate = estimate_state(KEY, rows, day(5, 5))
    assert estimate is not None and estimate.claims == 4
    assert set(estimate.contributors) == {"c", "d"}
    assert estimate.median == 0 and estimate.spread == 2
    assert estimate_state(KEY, rows, day(4, 30)) is None
    original = claim("a", 0, day(5, 1), group="owner")
    later = (
        claim("b", 1, day(7, 1), group="owner", cluster="shared"),
        claim("c", 1, day(7, 2), cluster="shared"),
        claim("d", -1, day(7, 3)),
        claim("e", 1, day(7, 4)),
    )
    assert resolve_state(original, (), later, freeze_at=day(8, 1), as_of=day(8, 2)) is None


def test_conflicting_simultaneous_objective_revisions_abstain() -> None:
    from quant_platform.state_factors import latest_measurement

    row = ObjectiveObservation(KEY, 1, day(7, 3), "x", "official", "official", "story")
    conflict = replace(row, value=2, evidence_id="y")
    with pytest.raises(ValueError, match="same knowledge timestamp"):
        latest_measurement((row, conflict))
    original = claim("a", 0, day(5, 1))
    with pytest.raises(ValueError, match="same knowledge timestamp"):
        resolve_state(original, (row, conflict), (), freeze_at=day(8, 1), as_of=day(8, 1))
    # A genuinely later revision disambiguates an older vintage; exact duplicate values are fine.
    later = replace(conflict, known_at=day(7, 4))
    assert latest_measurement((row, conflict, later)) == later
    assert latest_measurement((row, replace(row, evidence_id="z"))) is not None
    with pytest.raises(ValueError, match="authoritative"):
        latest_measurement((row, replace(later, source="another")))
    with pytest.raises(ValueError, match="exact state target"):
        latest_measurement((row, replace(later, key=replace(KEY, entity="another"))))
