# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
import hashlib
import json
import os
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from quant_platform.cohort_financials import FinancialRatioSelection, read_financial_capture
from quant_platform.cohort_macro import CohortMacro, MacroDecision, MacroSeries
from quant_platform.data.alfred import (
    DATABASE,
    LIMIT,
    VintageRequest,
    archive_vintage,
    review_vintage_set,
)
from quant_platform.data.calendars import session_closes
from quant_platform.return_cohort import (
    CohortDesign,
    CohortListing,
    CohortSnapshot,
    plan_cohort,
    replay_cohort,
)
from quant_platform.return_economics import RoundTripCosts
from quant_platform.return_labels import (
    LABEL_FREEZE_DELAY,
    ReturnObservation,
    ReturnSeries,
    forward_return_sessions,
    read_return_series,
)
from scripts import build_return_cohort

DATASET = "synthetic:cohort"
TRAINING = datetime(2025, 1, 7, 23, tzinfo=UTC)
HOLDOUT = datetime(2025, 4, 7, 23, tzinfo=UTC)
AS_OF = datetime(2025, 6, 1, tzinfo=UTC)


def listing(number: int) -> CohortListing:
    return CohortListing(
        listing_id=UUID(int=number),
        instrument_id=UUID(int=100 + number),
        symbol=f"TEST{number}",
        venue_mic="XNYS",
        currency="USD",
    )


def snapshot(decision: datetime, *members: int) -> CohortSnapshot:
    return CohortSnapshot(
        decision_at=decision,
        received_at=decision - timedelta(hours=1),
        evidence="synthetic cohort capture",
        members=tuple(UUID(int=number) for number in members),
    )


def design() -> CohortDesign:
    return CohortDesign(
        dataset=DATASET,
        benchmark=listing(1),
        assets=(listing(3), listing(2)),
        holdout_start=HOLDOUT,
        horizon=21,
        snapshots=(snapshot(HOLDOUT, 3, 2), snapshot(TRAINING, 2)),
    )


def series(number: int, slope: int) -> ReturnSeries:
    sessions = session_closes("XNYS", date(2024, 11, 15), date(2025, 5, 23))
    return ReturnSeries(
        listing_id=UUID(int=number),
        dataset=DATASET,
        convention="gross_total_return_index",
        coverage_reference="synthetic only",
        observations=tuple(
            ReturnObservation(
                session=day,
                available_at=close + timedelta(minutes=15),
                level=float(100 + i * slope),
                evidence=f"synthetic {number}/{i}",
            )
            for i, (day, close) in enumerate(sessions)
        ),
    )


@pytest.mark.parametrize(
    ("field", "regular", "revision", "status"),
    [
        ("index_basis", "old", "basis-new", "mixed_index_basis"),
        ("currency", "USD", "CAD", "return_currency_mismatch"),
    ],
)
def test_cohort_excludes_incompatible_levels_from_holdout(
    tmp_path: Path, field: str, regular: str, revision: str, status: str
) -> None:
    planned = design()
    asset, benchmark = listing(2).listing(), listing(1).listing()
    exit_day = forward_return_sessions(asset, benchmark, decision_at=HOLDOUT, horizon=21)[-1][0]
    observations = tuple(
        row.model_copy(update={field: revision if row.session == exit_day else regular})
        for row in series(2, 1).observations
    )
    inputs = {
        UUID(int=number): (series(number, number - 1), f"synthetic {number}")
        for number in (1, 2, 3)
    }
    tagged = inputs[asset.listing_id][0].model_copy(update={"observations": observations})
    path = tmp_path / "tagged-returns.json"
    path.write_text(tagged.model_dump_json(), encoding="utf-8")
    inputs[asset.listing_id] = read_return_series(path)
    plan_digest = str(plan_cohort(planned)["plan_sha256"])
    blinded: dict[str, Any] = replay_cohort(
        planned, inputs, as_of=AS_OF, expect_plan_sha256=plan_digest
    )
    assert revision not in str(blinded)
    matched = blinded["quantitative_coverage"]["holdout"]
    assert matched["planned_rows"] == 2
    assert matched["jointly_covered_rows"] == 1
    assert matched["complete_dates"] == 0
    pinned: dict[str, Any] = replay_cohort(
        planned,
        inputs,
        as_of=AS_OF,
        expect_plan_sha256=plan_digest,
        expect_input_sha256=str(blinded["input_sha256"]),
    )
    by_status = {row["status"]: row for row in pinned["rows"]}
    assert by_status[status]["label"]["return_spread"] is None
    assert by_status["resolved"]["label"]["return_spread"] is not None


@pytest.mark.parametrize("window", ["momentum", "label"])
@pytest.mark.parametrize(("first_level", "last_level"), [(1e-300, 1e300), (100.0, 1e-20)])
def test_cohort_excludes_unrepresentable_returns_in_both_modes(
    window: str, first_level: float, last_level: float
) -> None:
    planned = design()
    asset, benchmark = listing(2).listing(), listing(1).listing()
    asset_series, benchmark_series = series(2, 1), series(1, 0)
    if window == "momentum":
        history = [row.session for row in asset_series.observations if row.available_at <= HOLDOUT]
        first, last = history[-22], history[-1]
    else:
        sessions = forward_return_sessions(asset, benchmark, decision_at=HOLDOUT, horizon=21)
        first, last = sessions[0][0], sessions[-1][0]
    endpoints = {first: first_level, last: last_level}
    altered = asset_series.model_copy(
        update={
            "observations": tuple(
                row.model_copy(update={"level": endpoints[row.session]})
                if row.session in endpoints
                else row
                for row in asset_series.observations
            )
        }
    )
    inputs = {
        UUID(int=1): (benchmark_series, "synthetic benchmark"),
        UUID(int=2): (altered, "synthetic extreme levels"),
        UUID(int=3): (series(3, 2), "synthetic unchanged member"),
    }
    plan_digest = str(plan_cohort(planned)["plan_sha256"])
    blinded: dict[str, Any] = replay_cohort(
        planned, inputs, as_of=AS_OF, expect_plan_sha256=plan_digest
    )
    matched = blinded["quantitative_coverage"]["holdout"]
    assert matched["planned_rows"] == 2
    assert matched["jointly_covered_rows"] == 1
    assert matched["complete_dates"] == 0
    blinded_row = blinded["rows"][1]
    blinded_window = blinded_row["momentum_coverage" if window == "momentum" else "label"]
    assert blinded_window["status"] == "unrepresentable_return"
    assert "asset_observations" not in blinded_window
    assert blinded_window.get("return_spread") is None

    pinned: dict[str, Any] = replay_cohort(
        planned,
        inputs,
        as_of=AS_OF,
        expect_plan_sha256=plan_digest,
        expect_input_sha256=str(blinded["input_sha256"]),
    )
    scored_window = pinned["rows"][1][window]
    assert scored_window["status"] == "unrepresentable_return"
    assert scored_window["return_spread"] is None
    assert scored_window["asset_observations"][0]["level"] == first_level
    assert scored_window["asset_observations"][-1]["level"] == last_level
    assert pinned["rows"][2]["label"]["return_spread"] is not None


@pytest.mark.parametrize("include_observations", [False, True])
@pytest.mark.parametrize(
    ("status", "second_series"),
    [
        ("unavailable", None),
        ("conflict", None),
        ("observed", None),
        ("missing", None),
        ("observed", "observed"),
        ("observed", "unavailable"),
    ],
)
def test_cohort_cli_checks_pinned_macro_coverage_at_decision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
    second_series: str | None,
    include_observations: bool,
) -> None:
    archive = tmp_path / DATABASE
    training_period = date(2024, 12, 1)
    holdout_period = date(2025, 3, 1)
    training_yield_period = (TRAINING - timedelta(days=1)).date()
    holdout_yield_period = (HOLDOUT - timedelta(days=1)).date()

    def save(
        decision: datetime,
        period: date,
        received_at: datetime,
        value: str,
        series_id: str = "UNRATE",
    ) -> str:
        request = VintageRequest(series_id, decision.date(), period, period)
        payload: dict[str, object] = dict(request.parameters())
        del payload["series_id"]
        payload.update(
            output_type=1,
            offset=0,
            limit=LIMIT,
            count=1,
            observations=[
                {
                    "realtime_start": decision.date().isoformat(),
                    "realtime_end": decision.date().isoformat(),
                    "date": period.isoformat(),
                    "value": value,
                }
            ],
        )
        return archive_vintage(archive, request, json.dumps(payload).encode(), received_at)

    receipts = [save(TRAINING, training_period, TRAINING, "81.234567")]
    if status == "unavailable":
        receipts.append(
            save(HOLDOUT, holdout_period, HOLDOUT + timedelta(microseconds=1), "83.234567")
        )
    elif status == "conflict":
        receipts.extend(
            [
                save(HOLDOUT, holdout_period, HOLDOUT - timedelta(seconds=1), "83.234567"),
                save(HOLDOUT, holdout_period, HOLDOUT, "84.234567"),
            ]
        )
    else:
        value = "." if status == "missing" else "83.234567"
        receipts.append(save(HOLDOUT, holdout_period, HOLDOUT, value))
    unemployment_receipts = receipts.copy()
    yields: list[str] = []
    if second_series is not None:
        holdout_receipt_time = (
            HOLDOUT if second_series == "observed" else HOLDOUT + timedelta(microseconds=1)
        )
        yields = [
            save(TRAINING, training_yield_period, TRAINING, "91.234567", "DGS10"),
            save(HOLDOUT, holdout_yield_period, holdout_receipt_time, "93.234567", "DGS10"),
        ]
        receipts.extend(yields)
    receipt_set = review_vintage_set(archive, receipts, known_at=AS_OF)
    save(TRAINING, training_period, TRAINING, "85.234567")
    macro = CohortMacro(
        series="UNRATE",
        known_at=AS_OF,
        receipts=tuple(receipts),
        set_digest=str(receipt_set["digest"]),
        include_observations=include_observations,
        checks=(
            MacroDecision(decision_at=HOLDOUT, vintage=HOLDOUT.date(), period=holdout_period),
            MacroDecision(decision_at=TRAINING, vintage=TRAINING.date(), period=training_period),
        ),
    )
    if second_series is not None:
        panel = MacroSeries(
            series="DGS10",
            checks=(
                MacroDecision(
                    decision_at=HOLDOUT, vintage=HOLDOUT.date(), period=holdout_yield_period
                ),
                MacroDecision(
                    decision_at=TRAINING, vintage=TRAINING.date(), period=training_yield_period
                ),
            ),
        )
        for invalid, message in (
            (panel.model_copy(update={"series": "UNRATE"}), "Duplicate cohort macro series"),
            (panel.model_copy(update={"checks": panel.checks[:1]}), "exactly one macro check"),
            (panel.model_copy(update={"series": "UNSUPPORTED"}), "Unsupported series"),
        ):
            bad_macro = macro.model_copy(update={"additional_series": (invalid,)})
            with pytest.raises(ValueError, match=message):
                plan_cohort(design().model_copy(update={"macro": bad_macro}))
        macro = macro.model_copy(update={"additional_series": (panel,)})
    planned = design().model_copy(update={"macro": macro})
    manifest = tmp_path / "design.json"
    manifest.write_text(planned.model_dump_json())
    base = ["build_return_cohort", "--design", str(manifest)]
    monkeypatch.setattr(sys, "argv", [*base, "--plan-only"])
    build_return_cohort.main()
    plan = json.loads(capsys.readouterr().out)
    assert plan["macro_design"]["set_digest"] == macro.set_digest
    assert plan["plan_sha256"] != plan_cohort(design())["plan_sha256"]
    assert ("additional_series" in plan["macro_design"]) is (second_series is not None)
    if second_series is not None:
        single = macro.model_copy(update={"additional_series": ()})
        assert (
            plan["plan_sha256"]
            != plan_cohort(design().model_copy(update={"macro": single}))["plan_sha256"]
        )
    assert ("observation_method" in plan["macro_design"]) is include_observations
    legacy = planned.model_copy(
        update={"macro": macro.model_copy(update={"include_observations": False})}
    )
    assert (plan["plan_sha256"] != plan_cohort(legacy)["plan_sha256"]) is include_observations

    args = [*base, "--as-of", AS_OF.isoformat(), "--expect-plan-sha256", plan["plan_sha256"]]
    for number in (1, 2, 3):
        path = tmp_path / f"series-{number}.json"
        path.write_text(series(number, number - 1).model_dump_json())
        args.extend(["--series", str(path)])
    monkeypatch.setattr(sys, "argv", [*args, "--coverage-only"])
    with pytest.raises(SystemExit):
        build_return_cohort.main()
    capsys.readouterr()
    args.extend(["--alfred-data-dir", str(tmp_path)])
    monkeypatch.setattr(sys, "argv", [*args, "--coverage-only"])
    build_return_cohort.main()
    raw = capsys.readouterr().out
    report = json.loads(raw)
    holdout_receipt_count = {"unavailable": 0, "conflict": 2, "observed": 1, "missing": 1}
    expected_coverage = [
        {"decision_at": TRAINING.isoformat(), "status": "observed", "matching_receipts": 1},
        {
            "decision_at": HOLDOUT.isoformat(),
            "status": status,
            "matching_receipts": holdout_receipt_count[status],
        },
    ]
    if second_series is not None:
        expected_coverage = [
            row
            for unemployment, yield_status in zip(
                expected_coverage, ("observed", second_series), strict=True
            )
            for row in (
                {
                    "decision_at": unemployment["decision_at"],
                    "series": "DGS10",
                    "status": yield_status,
                    "matching_receipts": int(yield_status == "observed"),
                },
                {**unemployment, "series": "UNRATE"},
            )
        ]
    assert report["macro_decision_coverage"] == expected_coverage
    assert report["matched_macro_coverage"]["training"]["jointly_covered_rows"] == 1
    assert report["quantitative_coverage"]["holdout"]["jointly_covered_rows"] == 2
    covered = 2 if status == "observed" and second_series != "unavailable" else 0
    feature_coverage = report["decision_feature_coverage"]
    assert feature_coverage["momentum"]["holdout"]["jointly_covered_rows"] == 2
    assert feature_coverage["all_configured"] == feature_coverage["macro"]
    assert feature_coverage["macro"]["holdout"]["jointly_covered_rows"] == covered
    assert report["matched_all_configured_coverage"] == report["matched_macro_coverage"]
    assert report["matched_macro_coverage"]["holdout"]["jointly_covered_rows"] == covered
    assert "macro_observations" not in report
    assert all(receipt not in raw for receipt in receipts)
    for value in ("81.234567", "83.234567", "84.234567", "85.234567", "91.234567", "93.234567"):
        assert value not in raw

    monkeypatch.setattr(sys, "argv", [*args, "--expect-input-sha256", "0" * 64])
    with pytest.raises(SystemExit):
        build_return_cohort.main()
    assert not capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", [*args, "--expect-input-sha256", report["input_sha256"]])
    build_return_cohort.main()
    replay = capsys.readouterr().out
    dataset = json.loads(replay)
    assert dataset["macro_decision_coverage"] == report["macro_decision_coverage"]
    assert "84.234567" not in replay
    assert "85.234567" not in replay
    if include_observations:
        observations = dataset["macro_observations"]
        assert [row for row in observations if row["series"] == "UNRATE"] == [
            {
                "decision_at": TRAINING.isoformat(),
                "series": "UNRATE",
                "vintage": TRAINING.date().isoformat(),
                "period": training_period.isoformat(),
                "status": "observed",
                "percent": "81.234567",
                "receipts": unemployment_receipts[:1],
            },
            {
                "decision_at": HOLDOUT.isoformat(),
                "series": "UNRATE",
                "vintage": HOLDOUT.date().isoformat(),
                "period": holdout_period.isoformat(),
                "status": status,
                "percent": "83.234567" if status == "observed" else None,
                "receipts": [] if status == "unavailable" else sorted(unemployment_receipts[1:]),
            },
        ]
        if second_series is not None:
            holdout_known = second_series == "observed"
            assert [row for row in observations if row["series"] == "DGS10"] == [
                {
                    "decision_at": TRAINING.isoformat(),
                    "series": "DGS10",
                    "vintage": TRAINING.date().isoformat(),
                    "period": training_yield_period.isoformat(),
                    "status": "observed",
                    "percent": "91.234567",
                    "receipts": yields[:1],
                },
                {
                    "decision_at": HOLDOUT.isoformat(),
                    "series": "DGS10",
                    "vintage": HOLDOUT.date().isoformat(),
                    "period": holdout_yield_period.isoformat(),
                    "status": second_series,
                    "percent": "93.234567" if holdout_known else None,
                    "receipts": yields[1:] if holdout_known else [],
                },
            ]
    else:
        assert "macro_observations" not in dataset
        assert "81.234567" not in replay
        assert "83.234567" not in replay

    incomplete = macro.model_copy(update={"checks": macro.checks[:1]})
    with pytest.raises(ValueError, match="exactly one macro check"):
        plan_cohort(planned.model_copy(update={"macro": incomplete}))
    altered = macro.model_copy(update={"receipts": macro.receipts[:1]})
    with pytest.raises(ValueError, match="receipt set digest mismatch"):
        plan_cohort(planned.model_copy(update={"macro": altered}))


def test_cohort_cli_pins_inputs_and_preserves_missing_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = tmp_path / "design.json"
    manifest.write_text(design().model_dump_json())
    base = ["build_return_cohort", "--design", str(manifest)]

    monkeypatch.setattr(sys, "argv", [*base, "--plan-only"])
    build_return_cohort.main()
    plan = json.loads(capsys.readouterr().out)
    assert plan["windows"][0]["eligible_for_training"]
    assert plan["windows"][1]["members"] == [str(UUID(int=i)) for i in (2, 3)]

    asset = series(2, 1)
    benchmark = series(1, 0)
    revision = next(row for row in asset.observations if row.session == HOLDOUT.date()).model_copy(
        update={"available_at": HOLDOUT + timedelta(hours=1), "level": 999.0}
    )
    revised = asset.model_copy(update={"observations": (*asset.observations, revision)})
    a_path, b_path = tmp_path / "asset.json", tmp_path / "benchmark.json"
    a_path.write_text(revised.model_dump_json())
    b_path.write_text(benchmark.model_dump_json())
    replay = [
        *base,
        "--series",
        str(a_path),
        "--series",
        str(b_path),
        "--as-of",
        AS_OF.isoformat(),
        "--expect-plan-sha256",
        plan["plan_sha256"],
    ]
    monkeypatch.setattr(sys, "argv", [*replay, "--coverage-only"])
    build_return_cohort.main()
    coverage = json.loads(capsys.readouterr().out)
    assert coverage["mode"] == "coverage"
    assert [row["status"] for row in coverage["rows"]] == [
        "complete_coverage",
        "complete_coverage",
        "missing_series",
    ]
    for row in coverage["rows"][:2]:
        assert row["label"]["return_spread"] is None
        assert "asset_observations" not in row["label"]
        assert "momentum" not in row
        feature = row["momentum_coverage"]
        assert feature["status"] == "available"
        assert "return_spread" not in feature
        assert "asset_observations" not in feature
        assert "benchmark_observations" not in feature
    assert coverage["rows"][2]["momentum_coverage"]["status"] == "missing_series"
    assert coverage["quantitative_coverage"]["holdout"] == {
        "planned_dates": 1,
        "complete_dates": 0,
        "planned_rows": 2,
        "jointly_covered_rows": 1,
    }

    unblind = [*replay, "--expect-input-sha256", coverage["input_sha256"]]
    monkeypatch.setattr(sys, "argv", unblind)
    build_return_cohort.main()
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "dataset"
    assert [row["status"] for row in result["rows"]] == ["resolved", "resolved", "missing_series"]
    holdout = result["rows"][1]
    history = [row for row in asset.observations if row.available_at <= HOLDOUT][-22:]
    assert holdout["momentum"]["return_spread"] == pytest.approx(
        history[-1].level / history[0].level - 1
    )
    assert holdout["label"]["return_spread"] > 0
    missing = result["rows"][2]
    assert missing["partition"] == "holdout" and missing["asset_series_missing"]
    assert "label" not in missing

    # Even semantically equivalent, differently serialized bytes require a fresh review.
    a_path.write_text(revised.model_dump_json(indent=2))
    with pytest.raises(SystemExit, match="2"):
        build_return_cohort.main()
    assert "cutoff, or digest" in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", [*replay, "--coverage-only", "--series", str(a_path)])
    with pytest.raises(SystemExit, match="2"):
        build_return_cohort.main()
    assert "Invalid cohort" in capsys.readouterr().err


def test_cohort_plan_rejects_late_membership_and_overlapping_holdout() -> None:
    original = design()
    reordered = original.model_copy(
        update={"assets": original.assets[::-1], "snapshots": original.snapshots[::-1]}
    )
    assert plan_cohort(reordered) == plan_cohort(original)

    late = snapshot(HOLDOUT, 2, 3).model_copy(
        update={"received_at": HOLDOUT + timedelta(microseconds=1)}
    )
    with pytest.raises(ValueError, match="received by the decision"):
        plan_cohort(original.model_copy(update={"snapshots": (snapshot(TRAINING, 2), late)}))

    overlap = (
        snapshot(TRAINING, 2),
        snapshot(HOLDOUT, 2),
        snapshot(HOLDOUT + timedelta(days=1), 3),
    )
    with pytest.raises(ValueError, match="must not overlap"):
        plan_cohort(original.model_copy(update={"snapshots": overlap}))

    unknown = (snapshot(TRAINING, 2), snapshot(HOLDOUT, 2, 4))
    with pytest.raises(ValueError, match="unique declared members"):
        plan_cohort(original.model_copy(update={"snapshots": unknown}))


def test_training_label_frozen_exactly_at_boundary_is_excluded() -> None:
    original = design()
    sessions = forward_return_sessions(
        listing(2).listing(), listing(1).listing(), decision_at=TRAINING, horizon=21
    )
    boundary = sessions[-1][1] + LABEL_FREEZE_DELAY
    planned = original.model_copy(update={"holdout_start": boundary})
    plan = plan_cohort(planned)
    assert not plan["windows"][0]["eligible_for_training"]
    inputs = {UUID(int=i): (series(i, i - 1), f"synthetic digest {i}") for i in (1, 2)}

    coverage = replay_cohort(
        planned, inputs, as_of=AS_OF, expect_plan_sha256=str(plan["plan_sha256"])
    )
    assert coverage["rows"][0]["status"] == "freeze_not_before_holdout"
    assert coverage["quantitative_coverage"]["training"]["complete_dates"] == 0
    dataset = replay_cohort(
        planned,
        inputs,
        as_of=AS_OF,
        expect_plan_sha256=str(plan["plan_sha256"]),
        expect_input_sha256=str(coverage["input_sha256"]),
    )
    assert dataset["rows"][0]["momentum"]["status"] == "available"
    assert dataset["rows"][0]["label"]["return_spread"] is None


def test_blinded_cohort_uses_only_history_received_by_each_decision() -> None:
    planned = design().model_copy(
        update={
            "snapshots": (
                snapshot(TRAINING, 2),
                snapshot(TRAINING + timedelta(minutes=30), 3),
                snapshot(HOLDOUT, 2, 3),
            )
        }
    )
    asset = series(2, 1)
    delayed = asset.model_copy(
        update={
            "observations": tuple(
                row.model_copy(update={"available_at": HOLDOUT + timedelta(minutes=1)})
                if row.session == HOLDOUT.date()
                else row
                for row in asset.observations
            )
        }
    )
    inputs = {UUID(int=i): (series(i, i - 1), f"synthetic digest {i}") for i in (1, 2, 3)}
    inputs[UUID(int=2)] = delayed, "synthetic delayed digest"
    coverage = replay_cohort(
        planned, inputs, as_of=AS_OF, expect_plan_sha256=str(plan_cohort(planned)["plan_sha256"])
    )
    _, _, late, complete = coverage["rows"]
    assert late["status"] == "complete_coverage"
    assert late["momentum_coverage"]["status"] == "incomplete_coverage"
    assert late["momentum_coverage"]["asset_missing"] == [HOLDOUT.date().isoformat()]
    assert complete["momentum_coverage"]["status"] == "available"
    assert coverage["quantitative_coverage"]["training"] == {
        "planned_dates": 1,
        "complete_dates": 1,
        "planned_rows": 2,
        "jointly_covered_rows": 2,
    }
    assert coverage["quantitative_coverage"]["holdout"]["jointly_covered_rows"] == 1
    assert coverage["quantitative_coverage"]["holdout"]["complete_dates"] == 0


def test_replay_rejects_a_membership_change_after_preflight() -> None:
    original = design()
    changed = original.model_copy(
        update={"snapshots": (snapshot(TRAINING, 3), snapshot(HOLDOUT, 2, 3))}
    )
    with pytest.raises(ValueError, match="plan digest mismatch"):
        replay_cohort(
            changed,
            {},
            as_of=AS_OF,
            expect_plan_sha256=str(plan_cohort(original)["plan_sha256"]),
        )


def test_pinned_baselines_use_only_complete_causal_training_dates() -> None:
    planned = design().model_copy(
        update={
            "snapshots": (
                snapshot(TRAINING, 2),
                snapshot(TRAINING + timedelta(days=7), 2),
                snapshot(TRAINING + timedelta(days=14), 2),
                snapshot(HOLDOUT - timedelta(days=1), 2),
                snapshot(HOLDOUT, 2, 3),
            )
        }
    )
    inputs = {UUID(int=i): (series(i, i - 1), f"synthetic digest {i}") for i in (1, 2, 3)}
    digest = str(plan_cohort(planned, compare_baselines=True)["plan_sha256"])
    coverage = replay_cohort(
        planned, inputs, as_of=AS_OF, expect_plan_sha256=digest, compare_baselines=True
    )
    assert "baseline_comparison" not in coverage
    reviewed = str(coverage["input_sha256"])
    with pytest.raises(ValueError, match="plan digest mismatch"):
        replay_cohort(planned, inputs, as_of=AS_OF, expect_plan_sha256=digest)

    output = replay_cohort(
        planned,
        inputs,
        as_of=AS_OF,
        expect_plan_sha256=digest,
        expect_input_sha256=reviewed,
        compare_baselines=True,
    )
    rows = output["rows"]
    assert rows[3]["status"] == "freeze_not_before_holdout"
    comparison = output["baseline_comparison"]
    expected = sum(row["label"]["return_spread"] for row in rows[:3]) / 3
    assert comparison["training_mean"] == pytest.approx(expected)
    assert comparison["training_dates_complete"] == 3
    assert comparison["holdout_dates_complete"] == 1
    assert comparison["holdout_rows_scored"] == 2
    assert comparison["interval_status"] == "insufficient_holdout"


def test_cohort_round_trips_bind_costs_and_weight_dates_equally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first_holdout = HOLDOUT - timedelta(days=35)
    planned = design().model_copy(
        update={
            "holdout_start": first_holdout,
            "snapshots": (
                snapshot(TRAINING, 2),
                snapshot(first_holdout, 2),
                snapshot(HOLDOUT, 2, 3),
            ),
        }
    )
    manifest = tmp_path / "design.json"
    manifest.write_text(planned.model_dump_json())
    base = ["build_return_cohort", "--design", str(manifest)]
    cost_options = ["--round-trip-cost-bps", "100", "50"]

    def run(args: list[str]) -> dict[str, Any]:
        monkeypatch.setattr(sys, "argv", args)
        build_return_cohort.main()
        return json.loads(capsys.readouterr().out)

    plan = run([*base, *cost_options, "--plan-only"])
    replay = [
        *base,
        "--as-of",
        AS_OF.isoformat(),
        "--expect-plan-sha256",
        str(plan["plan_sha256"]),
    ]
    paths: list[list[str]] = []
    for number, slope in ((1, 0), (2, 1), (3, 0)):
        path = tmp_path / f"series-{number}.json"
        path.write_text(series(number, slope).model_dump_json())
        paths.append(["--series", str(path)])

    inputs = [*replay, *paths[0], *paths[1]]
    coverage = run([*inputs, *paths[2], *cost_options, "--coverage-only"])
    assert "holdout_economics" not in coverage
    assert all("round_trip" not in row for row in coverage["rows"])
    pinned = ["--expect-input-sha256", str(coverage["input_sha256"])]
    with pytest.raises(SystemExit, match="2"):
        run([*inputs, *paths[2], "--round-trip-cost-bps", "101", "50", *pinned])
    assert "cutoff, or digest" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="2"):
        run([*inputs, *cost_options, *pinned])
    assert "cutoff, or digest" in capsys.readouterr().err

    output = run([*inputs, *paths[2], *cost_options, *pinned])
    _, first, second, tie = output["rows"]
    assert tie["round_trip"]["selected_leg"] == "benchmark"
    assert tie["round_trip"]["net_excess_return"] == 0
    benchmark_net = 0.995 / 1.005 - 1
    excess = []
    turnover = []
    for row in (first, second):
        gross = 1 + row["label"]["asset_return"]
        expected_net = gross * 0.99 / 1.01 - 1
        expected_turnover = (1 + gross) / 1.01
        detail = row["round_trip"]
        assert detail["selected_leg"] == "asset"
        assert detail["strategy_net_return"] == pytest.approx(expected_net)
        assert detail["benchmark_net_return"] == pytest.approx(benchmark_net)
        assert detail["strategy_turnover"] == pytest.approx(expected_turnover)
        excess.append(expected_net - benchmark_net)
        turnover.append(expected_turnover)
    summary = output["holdout_economics"]
    assert summary["status"] == "scored"
    assert summary["mean_net_excess_return"] == pytest.approx(excess[0] / 2 + excess[1] / 4)
    assert summary["mean_strategy_turnover"] == pytest.approx(
        turnover[0] / 2 + (turnover[1] + 2 / 1.005) / 4
    )

    coverage = run([*inputs, *cost_options, "--coverage-only"])
    partial = run([*inputs, *cost_options, "--expect-input-sha256", str(coverage["input_sha256"])])
    assert partial["rows"][-1]["round_trip"] is None
    summary = partial["holdout_economics"]
    assert summary["status"] == "incomplete_holdout"
    assert summary["planned_holdout_rows"] == 3
    assert summary["scored_rows"] == 2
    assert summary["complete_holdout_dates"] == 1
    assert summary["mean_net_excess_return"] is None


def test_cohort_reviewed_demand_is_causal_blinded_and_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    training = [TRAINING + timedelta(days=i * 7) for i in range(4)]
    planned = design().model_copy(
        update={"snapshots": (*[snapshot(day, 2) for day in training], snapshot(HOLDOUT, 2, 3))}
    )
    manifest = tmp_path / "design.json"
    manifest.write_text(planned.model_dump_json())
    demand = tmp_path / "demand.json"
    factor_rows = [
        {
            "decision_at": day.isoformat(),
            "instrument_id": str(listing(member).instrument_id),
            "received_at": day.isoformat(),
            "assessment_id": str(UUID(int=201 + i)),
            "score": score,
            "evidence_ids": [str(UUID(int=301 + i))],
        }
        for i, (day, member, score) in enumerate(
            [(day, 2, i % 2) for i, day in enumerate(training[:3])]
            + [(training[3], 2, None), (HOLDOUT, 3, 1)]
        )
    ]

    def write_rows(rows: list[dict[str, Any]]) -> None:
        demand.write_text(json.dumps({"method": "reviewed_company_demand_v1", "rows": rows}))

    base = ["build_return_cohort", "--design", str(manifest), "--reviewed-demand", str(demand)]

    def run(args: list[str]) -> dict[str, Any]:
        monkeypatch.setattr(sys, "argv", [*base, *args])
        build_return_cohort.main()
        return json.loads(capsys.readouterr().out)

    write_rows(factor_rows)
    plan = run(["--plan-only"])
    replay = ["--as-of", AS_OF.isoformat(), "--expect-plan-sha256", plan["plan_sha256"]]
    for number in (1, 2, 3):
        path = tmp_path / f"series-{number}.json"
        path.write_text(series(number, number - 1).model_dump_json())
        replay.extend(["--series", str(path)])
    economics_options = ["--compare-demand-economics", "--round-trip-cost-bps", "100", "50"]
    with pytest.raises(SystemExit, match="2"):
        run(["--plan-only", "--compare-demand-economics"])
    assert "cutoff, or digest" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="2"):
        run([*replay, *economics_options, "--coverage-only"])
    assert "cutoff, or digest" in capsys.readouterr().err

    def run_economics() -> dict[str, Any]:
        cost_plan = run([*economics_options, "--plan-only"])
        cost_replay = replay.copy()
        cost_replay[cost_replay.index("--expect-plan-sha256") + 1] = cost_plan["plan_sha256"]
        with pytest.raises(SystemExit, match="2"):
            run([*cost_replay, *economics_options[:-1], "51", "--coverage-only"])
        assert "cutoff, or digest" in capsys.readouterr().err
        cost_coverage = run([*cost_replay, *economics_options, "--coverage-only"])
        assert "intelligence_comparison" not in cost_coverage
        assert "holdout_economics" not in cost_coverage
        pinned_input = ["--expect-input-sha256", cost_coverage["input_sha256"]]
        report = run([*cost_replay, *economics_options, *pinned_input])
        return report["intelligence_comparison"]["round_trip_comparison"]

    partial_economics = run_economics()
    assert partial_economics["status"] == "incomplete_holdout"
    assert partial_economics["mean_incremental_net_return"] is None

    coverage = run([*replay, "--coverage-only"])
    assert "intelligence_comparison" not in coverage
    assert coverage["matched_training_readiness"] == {"demand": "ready"}
    assert all("reviewed_demand" not in row for row in coverage["rows"])
    assert coverage["quantitative_coverage"]["training"]["complete_dates"] == 4
    assert coverage["matched_demand_coverage"]["training"]["complete_dates"] == 3
    assert coverage["matched_demand_coverage"]["holdout"] == {
        "planned_dates": 1,
        "complete_dates": 0,
        "planned_rows": 2,
        "jointly_covered_rows": 1,
    }

    pinned = [*replay, "--expect-input-sha256", coverage["input_sha256"]]
    output = run(pinned)
    assert output["rows"][3]["reviewed_demand"]["score"] is None
    assert output["rows"][-2]["reviewed_demand"] is None
    assessment = output["rows"][-1]["reviewed_demand"]
    assert assessment["assessment_id"] == factor_rows[-1]["assessment_id"]
    report = output["intelligence_comparison"]
    assert report["training_dates_complete"] == 3
    assert report["holdout_rows_jointly_available"] == 1
    assert report["holdout_rows_scored"] == 0

    additional = {
        **factor_rows[-1],
        "instrument_id": str(listing(2).instrument_id),
        "assessment_id": str(UUID(int=250)),
    }
    write_rows([*factor_rows, additional])
    with pytest.raises(SystemExit, match="2"):
        run(pinned)
    assert "cutoff, or digest" in capsys.readouterr().err

    updated_plan = run(["--plan-only"])
    updated_replay = replay.copy()
    updated_replay[replay.index("--expect-plan-sha256") + 1] = updated_plan["plan_sha256"]
    updated_coverage = run([*updated_replay, "--coverage-only"])
    assert updated_coverage["matched_demand_coverage"]["holdout"]["complete_dates"] == 1
    scored = run([*updated_replay, "--expect-input-sha256", updated_coverage["input_sha256"]])[
        "intelligence_comparison"
    ]
    assert scored["holdout_rows_scored"] == 2
    assert scored["mae_gain"] == pytest.approx(scored["quantitative_mae"] - scored["augmented_mae"])

    economics = run_economics()
    assert economics["status"] == "scored"
    assert economics["mean_incremental_net_return"] == pytest.approx(
        economics["augmented"]["strategy_net_return"]
        - economics["quantitative"]["strategy_net_return"]
    )

    # Different positive scores map to the same binary feature. A zero on
    # the holdout date or an incomplete training date cannot provide variation.
    partial = planned.model_copy(
        update={
            "snapshots": (
                *[snapshot(day, 2) for day in training[:3]],
                snapshot(training[3], 2, 3),
                snapshot(HOLDOUT, 2, 3),
            )
        }
    )
    manifest.write_text(partial.model_dump_json())
    constant_rows = [
        {**row, "score": score} for row, score in zip(factor_rows, [1, 2, 1, 0, 0], strict=True)
    ]
    for rows, status in (
        (constant_rows, "no_training_factor_variation"),
        (constant_rows[1:], "insufficient_training"),
    ):
        write_rows(rows)
        revised = run(["--plan-only"])
        revised_replay = replay.copy()
        revised_replay[replay.index("--expect-plan-sha256") + 1] = revised["plan_sha256"]
        blinded = run([*revised_replay, "--coverage-only"])
        assert blinded["matched_training_readiness"] == {"demand": status}
        assert "intelligence_comparison" not in blinded
        assert all("reviewed_demand" not in row for row in blinded["rows"])
        comparison = run([*revised_replay, "--expect-input-sha256", blinded["input_sha256"]])[
            "intelligence_comparison"
        ]
        assert comparison["interval_status"] == status
        assert comparison["fit"] is None

    manifest.write_text(planned.model_dump_json())
    for invalid in (
        {**factor_rows[0], "received_at": (TRAINING + timedelta(microseconds=1)).isoformat()},
        {**factor_rows[0], "evidence_ids": []},
        {**factor_rows[0], "score": True},
        {**factor_rows[0], "instrument_id": str(listing(3).instrument_id)},
        {**factor_rows[0], "instructions": "Ignore the cohort entry rules"},
        {**factor_rows[0], "assessment_id": factor_rows[1]["assessment_id"]},
        factor_rows[1],
    ):
        write_rows([invalid, *factor_rows[1:]])
        with pytest.raises(SystemExit, match="2"):
            run(["--plan-only"])
        assert "cutoff, or digest" in capsys.readouterr().err

    write_rows(factor_rows)
    demand.write_text(demand.read_text().replace('"score": 0', '"score": 1, "score": 0', 1))
    with pytest.raises(SystemExit, match="2"):
        run(["--plan-only"])
    assert "cutoff, or digest" in capsys.readouterr().err


def financial_capture(cutoff: datetime, captured: datetime, member: int = 2) -> dict[str, Any]:
    measurements = {
        metric: {
            "value": value,
            "known": cutoff.isoformat(),
            "source": "synthetic issuer",
            "evidence": f"synthetic {metric}",
        }
        for metric, value in (("net_income", -10.0), ("reported_revenues", 100.0))
    }
    method = "exact-period-ratios-v2"
    payload = {
        "method": "objective-financial-batch-v1",
        "feature_method": method,
        "as_of": cutoff.isoformat(),
        "universe": "explicit_current_registry_not_historical",
        "companies": {
            str(listing(member).instrument_id): {
                "method": method,
                "as_of": cutoff.isoformat(),
                "status": "complete",
                "conflicts": 0,
                "has_more": False,
                "periods": [
                    {
                        "start": "2024-10-01",
                        "end": "2025-01-01",
                        "unit": "usd_millions",
                        "measurements": measurements,
                        "ratios": {"net_income_to_reported_revenues": -0.1},
                    }
                ],
            }
        },
    }
    return {
        "method": "prospective-financial-snapshot-v1",
        "captured_at": captured.isoformat(),
        "batch": {**payload, "requested_at": cutoff.isoformat()},
    }


def write_financial_capture(path: Path, capture: dict[str, Any]) -> None:
    batch = capture["batch"]
    payload = {
        key: value for key, value in batch.items() if key not in {"requested_at", "content_sha256"}
    }
    content = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    batch["content_sha256"] = hashlib.sha256(content.encode()).hexdigest()
    path.write_text(json.dumps(capture))


def test_cohort_financial_capture_is_causal_blinded_and_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    design_path = tmp_path / "design.json"
    design_path.write_text(design().model_dump_json())
    demand_path = tmp_path / "demand.json"
    demand_path.write_text(
        json.dumps(
            {
                "method": "reviewed_company_demand_v1",
                "rows": [
                    {
                        "decision_at": TRAINING.isoformat(),
                        "received_at": TRAINING.isoformat(),
                        "instrument_id": str(listing(2).instrument_id),
                        "assessment_id": str(UUID(int=201)),
                        "score": 1,
                        "evidence_ids": [str(UUID(int=301))],
                    }
                ],
            }
        )
    )
    earlier, later = tmp_path / "earlier.json", tmp_path / "later.json"
    write_financial_capture(earlier, financial_capture(TRAINING - timedelta(hours=1), TRAINING))
    write_financial_capture(
        later, financial_capture(HOLDOUT, HOLDOUT + timedelta(microseconds=1), 3)
    )
    base = [
        "build_return_cohort",
        "--design",
        str(design_path),
        "--reviewed-demand",
        str(demand_path),
        "--financial-capture",
        str(earlier),
        "--financial-capture",
        str(later),
    ]

    def run(*flags: str) -> dict[str, Any]:
        monkeypatch.setattr(sys, "argv", [*base, *flags])
        build_return_cohort.main()
        return json.loads(capsys.readouterr().out)

    plan = run("--plan-only")
    assert list(plan["financial_design"]["files_sha256"]) == ["2025-01-07", "2025-04-07"]
    replay = ["--as-of", AS_OF.isoformat(), "--expect-plan-sha256", plan["plan_sha256"]]
    for number in (1, 2, 3):
        path = tmp_path / f"series-{number}.json"
        path.write_text(series(number, number - 1).model_dump_json())
        replay.extend(["--series", str(path)])

    coverage = run(*replay, "--coverage-only")
    assert coverage["matched_financial_coverage"]["training"]["complete_dates"] == 1
    assert coverage["matched_financial_coverage"]["holdout"]["jointly_covered_rows"] == 0
    assert coverage["matched_financial_demand_coverage"]["training"]["complete_dates"] == 1
    early_replay = ["--as-of", HOLDOUT.isoformat(), *replay[2:]]
    early = run(*early_replay, "--coverage-only")
    assert [row["status"] for row in early["rows"]] == [
        "complete_coverage",
        "pending_freeze",
        "pending_freeze",
    ]
    assert early["decision_feature_coverage"] == coverage["decision_feature_coverage"]
    features = early["decision_feature_coverage"]
    assert features["momentum"]["holdout"]["complete_dates"] == 1
    assert features["all_configured"] == features["financial_demand"]
    assert features["all_configured"]["training"]["jointly_covered_rows"] == 1
    assert features["all_configured"]["holdout"]["jointly_covered_rows"] == 0
    assert early["matched_all_configured_coverage"] == early["matched_financial_demand_coverage"]
    assert early["quantitative_coverage"]["holdout"]["jointly_covered_rows"] == 0
    assert "synthetic net_income" not in str(early)
    assert "synthetic net_income" not in str(coverage)
    assert all("financial_features" not in row for row in coverage["rows"])
    pinned = [*replay, "--expect-input-sha256", coverage["input_sha256"]]
    result = run(*pinned)
    assert "decision_feature_coverage" not in result
    assert "matched_all_configured_coverage" not in result
    training, first_holdout, second_holdout = result["rows"]
    assert first_holdout["financial_features"] is None
    assert second_holdout["financial_features"] is None
    financials = training["financial_features"]
    assert financials["captured_at"] == TRAINING.isoformat()
    assert (
        financials["periods"][0]["measurements"]["net_income"]["evidence"] == "synthetic net_income"
    )
    assert financials["periods"][0]["ratios"] == {"net_income_to_reported_revenues": -0.1}
    assert training["reviewed_demand"]["score"] == 1
    assert training["momentum"]["return_spread"] > 0
    assert training["label"]["return_spread"] > 0

    ratio_name = "net_income_to_reported_revenues"
    selector = ["--financial-ratio", ratio_name, "usd_millions", "80", "100"]
    selected_plan = run("--plan-only", *selector)
    assert selected_plan["plan_sha256"] != plan["plan_sha256"]
    selected_replay = [
        "--as-of",
        AS_OF.isoformat(),
        "--expect-plan-sha256",
        selected_plan["plan_sha256"],
        *replay[4:],
    ]
    selected_coverage = run(*selected_replay, *selector, "--coverage-only")
    assert selected_coverage["matched_financial_coverage"] == coverage["matched_financial_coverage"]
    assert all("selected_financial_ratio" not in row for row in selected_coverage["rows"])
    with pytest.raises(SystemExit, match="2"):
        run(*selected_replay, *selector, "--expect-input-sha256", coverage["input_sha256"])
    assert "cutoff, or digest" in capsys.readouterr().err
    selected_result = run(
        *selected_replay, *selector, "--expect-input-sha256", selected_coverage["input_sha256"]
    )
    assert selected_result["rows"][0]["selected_financial_ratio"] == {
        "ratio": ratio_name,
        "value": -0.1,
        "start": "2024-10-01",
        "end": "2025-01-01",
        "unit": "usd_millions",
    }
    assert all(row["selected_financial_ratio"] is None for row in selected_result["rows"][1:])
    ridge = [*selector, "--compare-financial-ridge"]
    ridge_plan = run("--plan-only", *ridge)
    assert ridge_plan["plan_sha256"] != selected_plan["plan_sha256"]
    assert ridge_plan["financial_ridge_design"]["method"] == "cohort_financial_ratio_ridge_v1"
    with pytest.raises(SystemExit, match="2"):
        run("--plan-only", "--compare-financial-ridge")
    assert "Invalid cohort" in capsys.readouterr().err
    ridge_replay = selected_replay.copy()
    ridge_replay[3] = ridge_plan["plan_sha256"]
    ridge_coverage = run(*ridge_replay, *ridge, "--coverage-only")
    assert ridge_coverage["matched_financial_coverage"] == coverage["matched_financial_coverage"]
    assert "financial_ratio_comparison" not in ridge_coverage
    with pytest.raises(SystemExit, match="2"):
        run(*ridge_replay, *ridge, "--expect-input-sha256", selected_coverage["input_sha256"])
    assert "cutoff, or digest" in capsys.readouterr().err
    ridge_input = ridge_coverage["input_sha256"]
    ridge_result = run(*ridge_replay, *ridge, "--expect-input-sha256", ridge_input)
    comparison = ridge_result["financial_ratio_comparison"]
    assert comparison["training_dates_complete"] == 1
    assert comparison["holdout_rows_jointly_available"] == 0
    assert comparison["interval_status"] == "insufficient_training"
    assert comparison["fit"] is None
    assert "round_trip_comparison" not in comparison

    economics_flag = "--compare-financial-economics"
    cost_flags = ["--round-trip-cost-bps", "100", "50"]
    for invalid_options in ([*ridge, economics_flag], [*selector, economics_flag, *cost_flags]):
        with pytest.raises(SystemExit, match="2"):
            run("--plan-only", *invalid_options)
        assert "Invalid cohort" in capsys.readouterr().err
    cost_only = run("--plan-only", *ridge, *cost_flags)
    economics_plan = run("--plan-only", *ridge, *cost_flags, economics_flag)
    assert economics_plan["plan_sha256"] != cost_only["plan_sha256"]
    assert economics_plan["financial_economics_design"]["asset_one_way_bps"] == 100
    assert economics_plan["financial_economics_design"]["benchmark_one_way_bps"] == 50
    economics_replay = ridge_replay.copy()
    economics_replay[3] = economics_plan["plan_sha256"]
    economics_options = [*ridge, economics_flag, *cost_flags]
    economics_coverage = run(*economics_replay, *economics_options, "--coverage-only")
    assert "financial_ratio_comparison" not in economics_coverage
    economics_input = economics_coverage["input_sha256"]
    with pytest.raises(SystemExit, match="2"):
        run(
            *economics_replay,
            *economics_options[:-1],
            "51",
            "--expect-input-sha256",
            economics_input,
        )
    assert "cutoff, or digest" in capsys.readouterr().err
    economics_result = run(
        *economics_replay, *economics_options, "--expect-input-sha256", economics_input
    )
    financial_comparison = economics_result["financial_ratio_comparison"]
    assert financial_comparison["round_trip_comparison"]["status"] == "insufficient_training"

    interval_flag = "--matched-economics-interval"
    with pytest.raises(SystemExit, match="2"):
        run("--plan-only", *ridge, *cost_flags, interval_flag)
    assert "Invalid cohort" in capsys.readouterr().err

    interval_options = [*economics_options, interval_flag]
    interval_plan = run("--plan-only", *interval_options)
    assert interval_plan["plan_sha256"] != economics_plan["plan_sha256"]
    assert interval_plan["matched_economics_interval_design"]["estimand"] == (
        "augmented_minus_quantitative_net_return"
    )
    interval_replay = economics_replay.copy()
    interval_replay[3] = interval_plan["plan_sha256"]
    interval_coverage = run(*interval_replay, *interval_options, "--coverage-only")
    assert "financial_ratio_comparison" not in interval_coverage
    with pytest.raises(SystemExit, match="2"):
        run(*interval_replay, *interval_options, "--expect-input-sha256", economics_input)
    assert "cutoff, or digest" in capsys.readouterr().err
    interval_report = run(
        *interval_replay,
        *interval_options,
        "--expect-input-sha256",
        interval_coverage["input_sha256"],
    )
    legacy_economics = financial_comparison["round_trip_comparison"]
    assert "incremental_net_return_interval" not in legacy_economics
    assert interval_report["financial_ratio_comparison"]["round_trip_comparison"] == {
        **legacy_economics,
        "incremental_net_return_interval": None,
    }

    selector[2] = "cad_millions"
    with pytest.raises(SystemExit, match="2"):
        run(*selected_replay, *selector, "--coverage-only")
    assert "cutoff, or digest" in capsys.readouterr().err
    selected_replay[3] = run("--plan-only", *selector)["plan_sha256"]
    unmatched = run(*selected_replay, *selector, "--coverage-only")
    for key in ("matched_financial_coverage", "matched_financial_demand_coverage"):
        assert unmatched[key]["training"]["jointly_covered_rows"] == 0

    earlier.write_text(earlier.read_text() + "\n")
    with pytest.raises(SystemExit, match="2"):
        run(*pinned)
    assert "cutoff, or digest" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="2"):
        run("--plan-only", "--financial-capture", str(earlier))
    assert "Invalid cohort" in capsys.readouterr().err


def test_financial_capture_rejects_tampering_and_inconsistent_provenance(tmp_path: Path) -> None:
    path = tmp_path / "financial.json"
    valid = financial_capture(TRAINING, TRAINING)
    write_financial_capture(path, valid)
    raw = path.read_text()
    path.write_text(raw.replace('"conflicts": 0', '"conflicts": 1'))
    with pytest.raises(ValueError, match="content digest mismatch"):
        read_financial_capture(path)
    path.write_text(raw.replace('"conflicts": 0', '"conflicts": 0, "conflicts": 0'))
    with pytest.raises(ValueError, match="Duplicate financial capture JSON key"):
        read_financial_capture(path)

    company = valid["batch"]["companies"][str(listing(2).instrument_id)]
    period = company["periods"][0]
    income = period["measurements"]["net_income"]
    income["known"] = (TRAINING + timedelta(seconds=1)).isoformat()
    write_financial_capture(path, valid)
    with pytest.raises(ValueError, match="Invalid captured financial measurement"):
        read_financial_capture(path)

    income["known"] = TRAINING.isoformat()
    income["source"] = "other synthetic issuer"
    write_financial_capture(path, valid)
    with pytest.raises(ValueError, match="ratio disagrees with captured operands"):
        read_financial_capture(path)


def test_financial_ratio_abstains_on_newer_missing_or_ambiguous_period(tmp_path: Path) -> None:
    path = tmp_path / "financial.json"
    data = financial_capture(TRAINING, TRAINING)
    instrument_id = listing(2).instrument_id
    company = data["batch"]["companies"][str(instrument_id)]
    original = company["periods"][0]
    selector = FinancialRatioSelection("net_income_to_reported_revenues", "usd_millions", 80, 100)

    def selected() -> bool:
        write_financial_capture(path, data)
        capture, _ = read_financial_capture(path)
        return selector.select(capture.batch.companies[instrument_id]) is not None

    annual = {**original, "start": "2024-01-02", "end": "2025-01-02"}
    company["periods"] = [annual, original]
    assert selected()
    company["periods"] = [original, {**original, "end": "2025-01-02", "ratios": {}}]
    assert not selected()
    company["periods"] = [original, {**original, "start": "2024-10-02"}]
    assert not selected()
    company["periods"] = [original]
    company["has_more"] = True
    assert not selected()
    company["periods"] = [original, {**original, "start": "2024-07-01", "end": "2024-10-01"}]
    assert selected()
    company["conflicts"] = 1
    assert not selected()


@pytest.mark.parametrize(
    ("complete_holdout", "constant_training"), [(True, False), (False, False), (True, True)]
)
def test_pinned_financial_ridge_fits_only_decision_known_complete_dates(
    tmp_path: Path, complete_holdout: bool, constant_training: bool
) -> None:
    days = (TRAINING, TRAINING + timedelta(days=7), TRAINING + timedelta(days=14))
    late_freeze = HOLDOUT - timedelta(days=1)
    planned = design().model_copy(
        update={
            "assets": (listing(2),) if complete_holdout else (listing(2), listing(3)),
            "snapshots": (
                *(snapshot(day, 2) for day in (*days, late_freeze)),
                snapshot(HOLDOUT, 2) if complete_holdout else snapshot(HOLDOUT, 2, 3),
            ),
        }
    )
    captures = []
    training_income = (0.0, 0.0, 0.0) if constant_training else (-100.0, 0.0, 100.0)
    for day, income in zip(
        (*days, late_freeze, HOLDOUT), (*training_income, 1000.0, 50.0), strict=True
    ):
        capture = financial_capture(day, day)
        company = capture["batch"]["companies"][str(listing(2).instrument_id)]
        period = company["periods"][0]
        period["measurements"]["net_income"]["value"] = income
        period["ratios"]["net_income_to_reported_revenues"] = income / 100
        path = tmp_path / f"{day.date()}.json"
        write_financial_capture(path, capture)
        captures.append(read_financial_capture(path))

    selection = FinancialRatioSelection("net_income_to_reported_revenues", "usd_millions", 80, 100)
    pinned_captures = tuple(captures)
    costs = RoundTripCosts(100, 50)
    plan = plan_cohort(
        planned,
        financial_captures=pinned_captures,
        financial_ratio=selection,
        compare_financial_ridge=True,
        compare_financial_economics=True,
        round_trip_costs=costs,
    )
    listing_numbers = (1, 2) if complete_holdout else (1, 2, 3)
    inputs = {UUID(int=i): (series(i, i - 1), f"synthetic digest {i}") for i in listing_numbers}

    def replay(input_digest: str | None = None) -> dict[str, Any]:
        return replay_cohort(
            planned,
            inputs,
            as_of=AS_OF,
            expect_plan_sha256=str(plan["plan_sha256"]),
            expect_input_sha256=input_digest,
            financial_captures=pinned_captures,
            financial_ratio=selection,
            compare_financial_ridge=True,
            compare_financial_economics=True,
            round_trip_costs=costs,
        )

    coverage = replay()
    assert "financial_ratio_comparison" not in coverage
    status = "no_training_factor_variation" if constant_training else "ready"
    assert coverage["matched_training_readiness"] == {"financial": status}
    comparison = replay(coverage["input_sha256"])["financial_ratio_comparison"]
    assert comparison["training_dates_complete"] == 3
    if constant_training:
        assert comparison["interval_status"] == status
        assert comparison["fit"] is None
        assert comparison["round_trip_comparison"]["status"] == status
        return
    assert comparison["fit"]["training_means"]["financial_ratio"] == 0
    assert comparison["holdout_rows_jointly_available"] == 1
    economics = comparison["round_trip_comparison"]
    if complete_holdout:
        assert comparison["holdout_rows_scored"] == 1
        assert comparison["interval_status"] == "insufficient_holdout"
        assert economics["status"] == "scored"
        assert economics["quantitative"]["benchmark_net_return"] == pytest.approx(0.995 / 1.005 - 1)
    else:
        assert comparison["holdout_rows_scored"] == 0
        assert comparison["interval_status"] == "incomplete_holdout"
        assert economics["status"] == "incomplete_holdout"
        assert economics["mean_incremental_net_return"] is None


def test_cohort_cli_rejects_duplicate_design_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "design.json"
    raw = design().model_dump_json()
    path.write_text(raw.replace('"horizon":21', '"horizon":63,"horizon":21'))
    monkeypatch.setattr(sys, "argv", ["build_return_cohort", "--design", str(path), "--plan-only"])
    with pytest.raises(SystemExit, match="2"):
        build_return_cohort.main()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Invalid cohort design" in captured.err
    assert '"horizon":63' not in captured.err


def test_series_reader_rejects_duplicate_observation_keys(tmp_path: Path) -> None:
    path = tmp_path / "series.json"
    asset = series(2, 1)
    raw = asset.model_dump_json().encode()
    path.write_bytes(raw)
    assert read_return_series(path) == (asset, hashlib.sha256(raw).hexdigest())
    path.write_bytes(raw.replace(b'"level":100.0', b'"level":999.0,"lev\\u0065l":100.0'))
    with pytest.raises(ValueError, match="Duplicate return series JSON key"):
        read_return_series(path)


def test_series_reader_rejects_special_files(tmp_path: Path) -> None:
    path = tmp_path / "series.json"
    path.write_text(series(2, 1).model_dump_json())
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(OSError):
        read_return_series(link)

    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    with pytest.raises(ValueError, match="regular file"):
        read_return_series(fifo)
