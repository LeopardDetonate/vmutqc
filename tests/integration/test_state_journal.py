# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""State normalization is causal; evaluation is immutable and source-specific."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from quant_platform import state_journal
from quant_platform.api import create_app
from quant_platform.information import Information, InformationStore
from quant_platform.state_journal import StateRecord, journal, record_state, reputation, resolve_due

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def test_api_confirmed_state_record(tmp_path: Path) -> None:
    path = "/api/company-factors/state-journal"
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        assert client.get(path).json()["records"] == []
        assert not (tmp_path / "information.sqlite").exists()
        evidence = str(uuid4())
        assert (
            client.post(
                "/api/information",
                headers=HEADERS,
                json={
                    "id": evidence,
                    "source": "Example",
                    "title": "Demand will improve",
                    "listings": [],
                    "confirmed": True,
                },
            ).status_code
            == 200
        )
        body = {
            "id": str(uuid4()),
            "scope": "industry",
            "entity": "semiconductor",
            "factor": "demand_growth",
            "metric": "rating",
            "unit": "ordinal_-2_2",
            "period_start": "2027-01-01",
            "period_end": "2027-04-01",
            "kind": "claim",
            "source": "publisher:example",
            "group": "example",
            "evidence_cluster": "story:1",
            "evidence": evidence,
            "quote": "Demand will improve",
            "value": 1,
            "confirmed": True,
        }
        cutoff = datetime.now(UTC).isoformat()
        assert client.post(path, json=body).status_code == 403
        for changes in (
            {"quote": "invented quote"},
            {"value": 3},
            {"factor": "unknown"},
            {"scope": "company", "entity": str(uuid4())},
        ):
            assert client.post(path, headers=HEADERS, json=body | changes).status_code == 400
        assert client.post(path, headers=HEADERS, json=body).json() == {"inserted": 1}
        assert client.post(path, headers=HEADERS, json=body).json() == {"inserted": 0}
        assert client.post(path, headers=HEADERS, json=body | {"value": 2}).status_code == 400
        assert (
            client.post(
                path,
                headers=HEADERS,
                json=body
                | {
                    "id": str(uuid4()),
                },
            ).status_code
            == 400
        )
        assert client.get(path, params={"as_of": cutoff}).json()["records"] == []
        result = client.get(path).json()["records"]
        assert len(result) == 1 and result[0]["status"] == "pending"
        aggregate = f"{path}/{body['id']}/aggregate"
        assert client.get(aggregate, params={"as_of": cutoff}).status_code == 400
        estimate = client.get(aggregate).json()["estimate"]
        assert estimate["median"] == 1 and estimate["claims"] == 1


def test_immutable_resolution_and_reputation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "information.sqlite"

    # Synthetic clock drives actual append and evaluation paths without real historical claims.
    class Clock(datetime):
        current = datetime(2026, 5, 1, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(state_journal, "datetime", Clock)
    store = InformationStore(path)

    def append(source: str, value: float, when: datetime, *, kind: str = "claim") -> StateRecord:
        Clock.current = when
        evidence = uuid4()
        store.append(
            [Information(evidence, source, "Example evidence", "", "", when, when, (), "routine")]
        )
        row = StateRecord.model_validate(
            {
                "id": uuid4(),
                "scope": "global",
                "entity": "canada",
                "factor": "growth",
                "metric": "rating",
                "unit": "ordinal_-2_2",
                "period_start": date(2026, 6, 1),
                "period_end": date(2026, 7, 1),
                "kind": kind,
                "source": source,
                "group": source,
                "evidence_cluster": str(evidence),
                "evidence": evidence,
                "quote": "Example evidence",
                "value": value,
                "confirmed": True,
                "authored_at": when if kind == "claim" else None,
            }
        )
        assert record_state(path, row) == 1
        return row

    original = append("a", 2, datetime(2026, 5, 1, tzinfo=UTC))
    repeat = append("a", 1, datetime(2026, 5, 3, tzinfo=UTC))
    latest = append("a", 0, datetime(2026, 5, 4, tzinfo=UTC))
    for index, (source, value) in enumerate((("b", -1), ("c", 0), ("d", 1))):
        append(source, value, datetime(2026, 7, 1, tzinfo=UTC) + timedelta(days=index))
    Clock.current = datetime(2026, 7, 29, tzinfo=UTC)
    assert resolve_due(path) == 0
    append("late", 2, datetime(2026, 8, 1, tzinfo=UTC), kind="objective")
    cutoff = Clock.current
    assert resolve_due(path, limit=1) == 1
    assert resolve_due(path) == 5
    assert resolve_due(path) == 0
    rows = journal(path, cutoff)["records"]
    assert isinstance(rows, list)
    by_id = {r["id"]: r for r in rows}
    assert by_id[str(original.id)]["evaluation"]["label"]["value"] == 0
    assert by_id[str(repeat.id)]["status"] == "crowd_proxy"
    assert by_id[str(latest.id)]["evaluation"]["error"]["absolute_error"] == 0
    groups = reputation(path, "a", cutoff)["groups"]
    # Actual lead days differ by one day, across bucket boundary; each group is separate.
    assert isinstance(groups, list) and sum(g["samples"] for g in groups) == 2
    assert reputation(path, "a", cutoff - timedelta(microseconds=1))["groups"] == []
    Clock.current += timedelta(days=1)
    assert resolve_due(path) == 0
    assert journal(path, cutoff)["records"] == rows


def test_daily_state_snapshots_are_actual_and_immutable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quant_platform.state_journal import aggregate, capture_states

    path = tmp_path / "information.sqlite"
    assert capture_states(path) == 0 and not path.exists()

    class Clock(datetime):
        current = datetime(2026, 5, 1, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(state_journal, "datetime", Clock)
    store = InformationStore(path)

    def append(source: str, value: float, entity: str = "canada") -> StateRecord:
        evidence = uuid4()
        store.append(
            [
                Information(
                    evidence, source, "Example evidence", "", "", None, Clock.current, (), "routine"
                )
            ]
        )
        row = StateRecord.model_validate(
            {
                "id": uuid4(),
                "scope": "global",
                "entity": entity,
                "factor": "growth",
                "metric": "rating",
                "unit": "ordinal_-2_2",
                "period_start": "2026-06-01",
                "period_end": "2026-07-01",
                "kind": "claim",
                "source": source,
                "group": source,
                "evidence_cluster": str(evidence),
                "evidence": evidence,
                "quote": "Example evidence",
                "value": value,
                "confirmed": True,
            }
        )
        assert record_state(path, row) == 1
        return row

    first = append("a", 2)
    append("a", 1, "japan")
    before = Clock.current
    assert aggregate(path, first.id, before)["snapshots"] == []
    Clock.current += timedelta(hours=1)
    assert capture_states(path, limit=1) == 1
    assert capture_states(path, limit=1) == 1
    assert capture_states(path) == 0
    frozen = aggregate(path, first.id, Clock.current)["snapshots"]
    assert len(frozen) == 1 and frozen[0]["estimate"]["median"] == 2
    assert aggregate(path, first.id, before)["snapshots"] == []
    Clock.current += timedelta(hours=1)
    append("b", 0)
    assert capture_states(path) == 0
    now = aggregate(path, first.id, Clock.current)
    assert now["estimate"]["median"] == 1 and now["snapshots"] == frozen
    Clock.current += timedelta(days=3)
    assert capture_states(path) == 2
    later = aggregate(path, first.id, Clock.current)["snapshots"]
    assert len(later) == 2 and later[0]["estimate"]["median"] == 1
    assert later[1:] == frozen
    Clock.current = datetime(2026, 9, 1, tzinfo=UTC)
    assert capture_states(path) == 0


def test_objective_inspection_uses_actual_versions_and_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quant_platform.state_journal import aggregate

    path = tmp_path / "information.sqlite"

    class Clock(datetime):
        current = datetime(2026, 7, 1, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(state_journal, "datetime", Clock)
    store = InformationStore(path)

    def append(value: float, source: str = "official") -> StateRecord:
        evidence = uuid4()
        store.append(
            [
                Information(
                    evidence,
                    source,
                    "Released measurement",
                    "",
                    "",
                    None,
                    Clock.current,
                    (),
                    "routine",
                )
            ]
        )
        row = StateRecord.model_validate(
            {
                "id": uuid4(),
                "scope": "global",
                "entity": "canada",
                "factor": "inflation",
                "metric": "cpi",
                "unit": "percent",
                "period_start": "2026-06-01",
                "period_end": "2026-07-01",
                "kind": "objective",
                "source": source,
                "group": source,
                "evidence_cluster": str(evidence),
                "evidence": evidence,
                "quote": "Released measurement",
                "value": value,
                "confirmed": True,
            }
        )
        assert record_state(path, row) == 1
        return row

    first = append(2.0)
    early = Clock.current
    Clock.current += timedelta(days=1)
    revised = append(2.1)
    historical = aggregate(path, first.id, early)
    assert historical["measurement"]["observation"]["value"] == 2.0
    assert historical["estimate"] is None and historical["snapshots"] == []
    current = aggregate(path, first.id, Clock.current)["measurement"]
    assert current["observation"]["value"] == 2.1
    assert current["observation"]["evidence_id"] == str(revised.evidence)
    append(2.2)  # simultaneous conflict, not an arbitrary evidence-ID tie-break
    assert aggregate(path, first.id, Clock.current)["measurement"] == {
        "status": "conflict",
        "observation": None,
    }
    Clock.current += timedelta(days=1)
    append(2.3)
    assert aggregate(path, first.id, Clock.current)["measurement"]["observation"]["value"] == 2.3
    Clock.current += timedelta(days=1)
    append(2.3, "other")
    assert aggregate(path, first.id, Clock.current)["measurement"]["status"] == "conflict"


@pytest.mark.parametrize("outcome", ["scored", "conflict", "dependent_measurement", "missing"])
def test_aggregate_accuracy_uses_one_causal_snapshot_and_fixed_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from quant_platform.state_journal import aggregate, aggregate_accuracy, capture_states

    path = tmp_path / "information.sqlite"
    empty = aggregate_accuracy(path, datetime.now(UTC))
    assert empty["records"] == []
    assert empty["inventory"]["journal_status"] == "database_missing"
    assert not path.exists()

    class Clock(datetime):
        current = datetime(2026, 5, 20, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(state_journal, "datetime", Clock)
    store = InformationStore(path)

    def append(
        source: str, value: float, kind: str = "claim", group: str | None = None
    ) -> StateRecord:
        evidence = uuid4()
        store.append(
            [
                Information(
                    evidence, source, "Example data", "", "", None, Clock.current, (), "routine"
                )
            ]
        )
        row = StateRecord.model_validate(
            {
                "id": uuid4(),
                "scope": "global",
                "entity": "canada",
                "factor": "inflation",
                "metric": "cpi",
                "unit": "percent",
                "period_start": "2026-06-01",
                "period_end": "2026-07-01",
                "kind": kind,
                "source": source,
                "group": group or source,
                "evidence_cluster": str(evidence),
                "evidence": evidence,
                "quote": "Example data",
                "value": value,
                "confirmed": True,
            }
        )
        assert record_state(path, row) == 1
        return row

    assert aggregate_accuracy(path, Clock.current)["inventory"]["journal_status"] == (
        "journal_missing"
    )
    first = append("a", 1)
    before_capture = aggregate_accuracy(path, Clock.current)["inventory"]
    assert before_capture["claim_records"] == before_capture["claim_targets"] == 1
    assert before_capture["claim_targets_without_snapshot"] == 1
    assert before_capture["snapshot_targets"] == 0
    assert capture_states(path) == 1
    assert aggregate(path, first.id, Clock.current)["accuracy"]["status"] == (
        "pending_prediction_deadline"
    )
    Clock.current += timedelta(days=2)
    append("b", 3)
    assert capture_states(path) == 1  # median 2
    chosen = Clock.current
    Clock.current = datetime(2026, 5, 26, tzinfo=UTC)
    append("c", 10)
    assert capture_states(path) == 1  # too late for fixed lead-time protocol
    result = aggregate(path, first.id, Clock.current)["accuracy"]
    assert result["status"] == "pending_label" and result["prediction"] == 2
    assert result["captured"] == state_journal.stamp(chosen)
    Clock.current = datetime(2026, 7, 3, tzinfo=UTC)
    if outcome != "missing":
        append("official", 2.5, "objective", "a" if outcome == "dependent_measurement" else None)
    Clock.current += timedelta(days=1)
    if outcome == "scored":
        append("official", 4, "objective")  # use most recent value within freeze
    elif outcome == "conflict":
        append("official", 4, "objective")
        append("official", 5, "objective")
    assert aggregate(path, first.id, Clock.current)["accuracy"]["status"] == "pending_label"
    Clock.current = datetime(2026, 7, 31, tzinfo=UTC)
    report = aggregate_accuracy(path, Clock.current)
    assert len(report["records"]) == 1  # not three daily estimates
    inventory = report["inventory"]
    assert inventory["claim_records"] == inventory["snapshot_records"] == 3
    assert inventory["claim_targets"] == inventory["snapshot_targets"] == 1
    assert inventory["claim_targets_without_snapshot"] == 0
    assert inventory["exact_overlap_targets"] == (0 if outcome == "missing" else 1)
    assert inventory["objective_targets"] == inventory["exact_overlap_targets"]
    earlier = aggregate_accuracy(path, chosen)["inventory"]
    assert earlier["claim_records"] == earlier["snapshot_records"] == 2
    assert earlier["objective_records"] == 0
    result = aggregate(path, first.id, Clock.current)["accuracy"]
    expected_status = "no_objective_label" if outcome == "missing" else outcome
    assert result["status"] == expected_status
    assert report["records"][0]["status"] == expected_status
    if outcome == "scored":
        assert result["label"] == 4 and result["absolute_error"] == 2
        assert result["signed_error"] == -2
    else:
        assert "absolute_error" not in result
    Clock.current += timedelta(days=1)
    append("official", 99, "objective")  # late data never rewrites the label
    assert aggregate(path, first.id, Clock.current)["accuracy"] == result
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        response = client.get(
            "/api/company-factors/state-accuracy",
            params={
                "as_of": Clock.current.isoformat(),
            },
        )
        assert response.status_code == 200
        assert response.json()["records"][0]["status"] == expected_status


def test_reputation_replay_uses_only_comparable_prior_resolved_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quant_platform.state_journal import aggregate, aggregation_summary, capture_states

    path = tmp_path / "information.sqlite"

    class Clock(datetime):
        current = datetime(2025, 12, 20, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(state_journal, "datetime", Clock)
    store = InformationStore(path)
    period = ("2026-01-01", "2026-02-01")

    def append(
        source: str, value: float, kind: str = "claim", entity: str = "canada"
    ) -> StateRecord:
        evidence = uuid4()
        store.append(
            [
                Information(
                    evidence, source, "Example data", "", "", None, Clock.current, (), "routine"
                )
            ]
        )
        row = StateRecord.model_validate(
            {
                "id": uuid4(),
                "scope": "global",
                "entity": entity,
                "factor": "inflation",
                "metric": "cpi",
                "unit": "percent",
                "period_start": period[0],
                "period_end": period[1],
                "kind": kind,
                "source": source,
                "group": source,
                "evidence_cluster": str(evidence),
                "evidence": evidence,
                "quote": "Example data",
                "value": value,
                "confirmed": True,
            }
        )
        assert record_state(path, row) == 1
        return row

    append("a", 80)  # superseded; not another training sample
    append("b", 11)
    append("a", 100, entity="japan")  # a different entity; never pooled
    Clock.current += timedelta(days=1)
    append("a", 3)
    Clock.current = datetime(2026, 2, 2, tzinfo=UTC)
    append("official", 2, "objective")
    append("official", 2, "objective", "japan")
    Clock.current = datetime(2026, 3, 4, tzinfo=UTC)
    assert resolve_due(path) == 4

    period = ("2026-05-01", "2026-06-01")
    Clock.current = datetime(2026, 4, 20, tzinfo=UTC)
    append("a", 100)
    append("b", 2)
    Clock.current = datetime(2026, 6, 2, tzinfo=UTC)
    append("official", 2, "objective")

    period = ("2026-07-01", "2026-08-01")
    Clock.current = datetime(2026, 6, 20, tzinfo=UTC)
    first = append("a", 2)
    append("b", 10)
    append("c", 6)
    assert capture_states(path) == 2  # May remains in the recent-target window
    Clock.current = datetime(2026, 7, 2, tzinfo=UTC)
    assert resolve_due(path) == 2  # resolved only after frozen prediction
    Clock.current = datetime(2026, 8, 2, tzinfo=UTC)
    append("official", 3, "objective")
    Clock.current = datetime(2026, 9, 1, tzinfo=UTC)
    assert resolve_due(path) == 3  # the target's own labels must not enter weights
    report = aggregate(path, first.id, Clock.current)["accuracy"]
    assert report["status"] == "scored" and report["prediction"] == 6
    comparison = report["comparison"]
    weights = {row["source"]: row for row in comparison["weights"]}
    assert weights["a"]["samples"] == 1 and weights["a"]["mae"] == 1
    assert weights["b"]["samples"] == 1 and weights["b"]["mae"] == 9
    assert weights["c"]["weight"] == 1 and weights["c"]["samples"] == 0
    assert comparison["status"] == "weighted" and comparison["equal_mean"] == 6
    assert comparison["weighted_mean"] < 6
    assert comparison["weighted_mean_absolute_error"] < report["absolute_error"]
    summary = aggregation_summary(path, Clock.current)
    assert summary["targets"] == 2 and not summary["truncated"]
    assert summary["inventory"]["claim_targets"] == 4
    assert summary["inventory"]["claim_targets_without_snapshot"] == 2
    assert summary["inventory"]["exact_overlap_targets"] == 4
    assert summary["statuses"] == {"no_eligible_snapshot": 1, "scored": 1}
    assert summary["comparison_statuses"] == {"weighted": 1}
    group = summary["groups"][0]
    assert group["paired_targets"] == group["nonneutral_targets"] == 1
    assert group["weighted_wins_vs_mean"] == 1
    assert group["weighted_mean_mae"] == comparison["weighted_mean_absolute_error"]
    assert aggregation_summary(path, Clock.current, limit=1)["truncated"]
