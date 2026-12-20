from datetime import UTC, date, datetime, timedelta, timezone
from uuid import UUID

import pytest
from pydantic import ValidationError

from quant_platform.data.calendars import session_closes
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency
from quant_platform.return_economics import RoundTripCosts, holdout_economics
from quant_platform.return_labels import (
    ReturnObservation,
    ReturnSeries,
    forward_return_label,
    trailing_return_spread,
)

DECISION = datetime(2025, 1, 7, 12, tzinfo=UTC)
AS_OF = datetime(2025, 3, 15, tzinfo=UTC)


def listing(number: int, venue: str = "XNYS", currency: str = "USD") -> Listing:
    return Listing(
        ListingId(UUID(int=number)),
        InstrumentId(UUID(int=number + 100)),
        f"TEST{number}",
        venue,
        Currency(currency),
    )


def series(item: Listing, end_level: float) -> ReturnSeries:
    sessions = session_closes("XNYS", date(2025, 1, 8), date(2025, 3, 1))[:22]
    observations = tuple(
        ReturnObservation(
            session=day,
            available_at=close + timedelta(hours=1),
            level=end_level if i == 21 else 100.0,
            evidence=f"synthetic-{i}",
        )
        for i, (day, close) in enumerate(sessions)
    )
    return ReturnSeries(
        listing_id=item.listing_id,
        dataset="synthetic:gross-total-return",
        convention="gross_total_return_index",
        coverage_reference="synthetic only",
        observations=observations,
    )


def label(a: ReturnSeries, b: ReturnSeries, **kwargs):
    return forward_return_label(
        listing(1),
        listing(2, "XNAS"),
        a,
        b,
        **({"decision_at": DECISION, "horizon": 21, "as_of": AS_OF} | kwargs),
    )


def test_complete_forward_label_and_fixed_vintage() -> None:
    a, b = series(listing(1), 112), series(listing(2), 105)
    report = label(a, b)
    assert report["status"] == "resolved"
    assert report["entry_close"] == "2025-01-08T21:00:00+00:00"
    assert date(2025, 1, 9) not in {row.session for row in a.observations}
    assert report["asset_return"] == pytest.approx(0.12)
    assert report["benchmark_return"] == pytest.approx(0.05)
    assert report["return_spread"] == pytest.approx(0.07)
    revised = a.observations[-1].model_copy(update={"level": 120.0, "available_at": AS_OF})
    updated = a.model_copy(update={"observations": (*a.observations, revised)})
    later = label(updated, b, as_of=AS_OF + timedelta(days=2))
    assert report["content_sha256"] == later["content_sha256"]
    assert report["return_spread"] == later["return_spread"]
    before_freeze = revised.model_copy(
        update={"available_at": a.observations[-1].available_at + timedelta(hours=1)}
    )
    revised_early = a.model_copy(update={"observations": (*a.observations, before_freeze)})
    assert label(revised_early, b)["return_spread"] == pytest.approx(0.15)


def test_pending_missing_and_conflicting_versions() -> None:
    a, b = series(listing(1), 112), series(listing(2), 105)
    assert label(a, b, as_of=DECISION)["status"] == "pending_freeze"
    missing = a.model_copy(update={"observations": a.observations[1:]})
    incomplete = label(missing, b)
    assert incomplete["status"] == "incomplete_coverage"
    assert incomplete["asset_missing"] == ["2025-01-08"]
    assert incomplete["return_spread"] is None
    late = a.observations[0].model_copy(update={"available_at": AS_OF})
    assert (
        label(a.model_copy(update={"observations": (*missing.observations, late)}), b)["status"]
        == "incomplete_coverage"
    )
    conflict = a.observations[-1].model_copy(update={"level": 200.0})
    ambiguous = a.model_copy(update={"observations": (*a.observations, conflict)})
    assert label(ambiguous, b)["status"] == "conflicting_versions"
    duplicate = a.model_copy(update={"observations": (*a.observations, a.observations[-1])})
    assert label(duplicate, b)["content_sha256"] == label(a, b)["content_sha256"]


@pytest.mark.parametrize("coverage_only", [False, True])
def test_index_basis_is_checked_after_fixed_vintage_selection(coverage_only: bool) -> None:
    a, b = series(listing(1), 112), series(listing(2), 105)
    assert "index_basis" not in a.observations[0].model_dump(mode="json")
    a = a.model_copy(
        update={
            "observations": tuple(
                row.model_copy(update={"index_basis": "asset-original"}) for row in a.observations
            )
        }
    )
    b = b.model_copy(
        update={
            "observations": tuple(
                row.model_copy(update={"index_basis": "benchmark"}) for row in b.observations
            )
        }
    )
    baseline = label(a, b, coverage_only=coverage_only)
    assert baseline["status"] == ("complete_coverage" if coverage_only else "resolved")
    if coverage_only:
        assert "asset-original" not in str(baseline)
    else:
        assert baseline["asset_observations"][-1]["index_basis"] == "asset-original"
        assert baseline["return_spread"] == pytest.approx(0.07)

    last = a.observations[-1]
    rebased = last.model_copy(update={"index_basis": "asset-rebased"})
    tied = a.model_copy(update={"observations": (*a.observations, rebased)})
    assert label(tied, b, coverage_only=coverage_only)["status"] == "conflicting_versions"

    late = rebased.model_copy(update={"available_at": AS_OF})
    after_freeze = a.model_copy(update={"observations": (*a.observations, late)})
    assert label(after_freeze, b, coverage_only=coverage_only) == baseline

    for different_basis in ("asset-rebased", None):
        revision = last.model_copy(
            update={
                "index_basis": different_basis,
                "level": 1120.0,
                "available_at": last.available_at + timedelta(minutes=1),
            }
        )
        revised = a.model_copy(update={"observations": (*a.observations, revision)})
        report = label(revised, b, coverage_only=coverage_only)
        assert report["status"] == "mixed_index_basis"
        assert all(
            report[key] is None for key in ("asset_return", "benchmark_return", "return_spread")
        )
        if coverage_only:
            assert "asset_observations" not in report
            assert "asset-rebased" not in str(report)

    full_rebase = tuple(
        row.model_copy(
            update={
                "index_basis": "asset-rebased",
                "level": row.level * 10,
                "available_at": last.available_at + timedelta(minutes=1),
            }
        )
        for row in a.observations
    )
    revised = a.model_copy(update={"observations": (*a.observations, *full_rebase)})
    report = label(revised, b, coverage_only=coverage_only)
    assert report["status"] == baseline["status"]
    assert report["return_spread"] == baseline["return_spread"]


def test_decision_known_momentum_abstains_on_mixed_index_basis() -> None:
    asset, benchmark = listing(1), listing(2, "XNAS")
    a, b = series(asset, 112), series(benchmark, 105)
    decision = a.observations[-1].available_at
    revised = b.observations[-1].model_copy(update={"index_basis": "benchmark-rebased"})
    b = b.model_copy(update={"observations": (*b.observations[:-1], revised)})
    for coverage_only in (True, False):
        spread, report = trailing_return_spread(
            asset, benchmark, a, b, decision=decision, coverage_only=coverage_only
        )
        assert report["status"] == "mixed_index_basis"
        assert spread is None
        if coverage_only:
            assert "benchmark_observations" not in report


@pytest.mark.parametrize("basis", ["", "a\nb", "a" * 81, True])
def test_index_basis_rejects_invalid_tokens(basis: object) -> None:
    row = series(listing(1), 112).observations[0]
    with pytest.raises(ValidationError):
        ReturnObservation.model_validate({**row.model_dump(), "index_basis": basis})


@pytest.mark.parametrize("currency", ["usd", "USD\n", "USＤ", "USD/CAD", True])
def test_return_observation_rejects_invalid_currency(currency: object) -> None:
    row = series(listing(1), 112).observations[0]
    with pytest.raises(ValidationError):
        ReturnObservation.model_validate({**row.model_dump(), "currency": currency})


@pytest.mark.parametrize("coverage_only", [True, False])
def test_return_currency_uses_selected_versions(coverage_only: bool) -> None:
    asset, benchmark = listing(1), listing(2, "XNAS")
    a, b = series(asset, 112), series(benchmark, 105)
    assert "currency" not in a.observations[0].model_dump(mode="json")
    a = a.model_copy(
        update={
            "observations": tuple(
                row.model_copy(update={"currency": "USD"}) for row in a.observations
            )
        }
    )
    baseline = label(a, b, coverage_only=coverage_only)
    assert baseline["status"] == ("complete_coverage" if coverage_only else "resolved")
    if not coverage_only:
        assert baseline["asset_observations"][-1]["currency"] == "USD"
    wrong = a.model_copy(
        update={
            "observations": tuple(
                row.model_copy(update={"currency": "CAD"}) for row in a.observations
            )
        }
    )
    assert label(wrong, b, coverage_only=coverage_only)["status"] == "return_currency_mismatch"

    last = a.observations[-1]
    conflict = last.model_copy(update={"currency": "CAD"})
    tied = a.model_copy(update={"observations": (*a.observations, conflict)})
    assert label(tied, b, coverage_only=coverage_only)["status"] == "conflicting_versions"
    late = conflict.model_copy(update={"available_at": AS_OF})
    after_freeze = a.model_copy(update={"observations": (*a.observations, late)})
    assert label(after_freeze, b, coverage_only=coverage_only) == baseline

    for currency in ("CAD", None):
        revision = last.model_copy(
            update={"currency": currency, "available_at": last.available_at + timedelta(minutes=1)}
        )
        revised = a.model_copy(update={"observations": (*a.observations, revision)})
        report = label(revised, b, coverage_only=coverage_only)
        assert report["status"] == "return_currency_mismatch"
        assert all(
            report[key] is None for key in ("asset_return", "benchmark_return", "return_spread")
        )
        if coverage_only:
            assert "CAD" not in str(report)
        spread, momentum = trailing_return_spread(
            asset, benchmark, revised, b, decision=last.available_at, coverage_only=coverage_only
        )
        assert momentum["status"] == "available"
        assert spread == (None if coverage_only else pytest.approx(0.07))
        spread, momentum = trailing_return_spread(
            asset,
            benchmark,
            revised,
            b,
            decision=revision.available_at,
            coverage_only=coverage_only,
        )
        assert momentum["status"] == "return_currency_mismatch"
        assert spread is None
        if coverage_only:
            assert "CAD" not in str(momentum)


def test_coverage_only_distinguishes_late_receipts_and_conflicts() -> None:
    a, b = series(listing(1), 112), series(listing(2), 105)
    missing = [row.session.isoformat() for row in a.observations[:2]]
    late = a.observations[0].model_copy(update={"available_at": AS_OF})
    a = a.model_copy(update={"observations": (*a.observations[2:], late)})
    conflict = b.observations[-1].model_copy(update={"level": 200.0})
    b = b.model_copy(update={"observations": (*b.observations, conflict)})
    report = label(a, b, coverage_only=True)
    assert report["status"] == "conflicting_versions"
    assert report["asset_missing"] == missing
    assert report["asset_late_only"] == [late.session.isoformat()]
    assert report["benchmark_conflicts"] == [conflict.session.isoformat()]
    assert report["return_spread"] is None
    assert "asset_observations" not in report
    assert "content_sha256" not in report
    earlier = label(a, b, coverage_only=True, as_of=AS_OF - timedelta(days=1))
    assert earlier["asset_late_only"] == []
    assert earlier["asset_missing"] == report["asset_missing"]


def test_reject_invalid_convention_identity_calendar_and_receipts() -> None:
    a, b = series(listing(1), 112), series(listing(2), 105)
    with pytest.raises(ValidationError):
        ReturnSeries.model_validate(a.model_dump() | {"convention": "raw_close"})
    with pytest.raises(ValidationError):
        ReturnObservation.model_validate(a.observations[0].model_dump() | {"level": True})
    with pytest.raises(ValueError, match="matched listings"):
        forward_return_label(
            listing(1),
            listing(2, currency="CAD"),
            a,
            b,
            decision_at=DECISION,
            horizon=21,
            as_of=AS_OF,
        )
    with pytest.raises(ValueError, match="schedules"):
        forward_return_label(
            listing(1),
            listing(2, venue="XTSE"),
            a,
            b,
            decision_at=DECISION,
            horizon=21,
            as_of=AS_OF,
        )
    early = a.observations[0].model_copy(update={"available_at": DECISION})
    with pytest.raises(ValueError, match="precedes exchange close"):
        label(a.model_copy(update={"observations": (early, *a.observations[1:])}), b)
    weekend = a.observations[0].model_copy(update={"session": date(2025, 1, 11)})
    with pytest.raises(ValueError, match="non-session"):
        label(a.model_copy(update={"observations": (*a.observations, weekend)}), b)
    with pytest.raises(ValueError, match="timezone-aware"):
        label(a, b, as_of=AS_OF.replace(tzinfo=None))
    with pytest.raises(ValueError, match="unsupported horizon"):
        label(a, b, horizon=5)


def test_cli_reads_local_registered_series_without_creating_databases(
    tmp_path, monkeypatch, capsys
) -> None:
    import json
    import sys

    from quant_platform.data.registry import ReferenceListing, Registry
    from quant_platform.domain.instruments import AssetClass
    from scripts import inspect_return_label

    asset, benchmark = listing(1), listing(2, "XNAS")
    registry = Registry(tmp_path / "registry.sqlite")
    registry.register(ReferenceListing(asset, AssetClass.EQUITY))
    registry.register(ReferenceListing(benchmark, AssetClass.ETF))
    asset_path, benchmark_path = tmp_path / "asset.json", tmp_path / "benchmark.json"
    asset_path.write_text(series(asset, 90).model_dump_json())
    benchmark_path.write_text(series(benchmark, 95).model_dump_json())
    before = set(tmp_path.iterdir())
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "inspect_return_label",
            "--data",
            str(tmp_path),
            "--asset",
            str(asset_path),
            "--benchmark",
            str(benchmark_path),
            "--decision-at",
            DECISION.isoformat(),
            "--as-of",
            AS_OF.isoformat(),
            "--horizon",
            "21",
        ],
    )
    inspect_return_label.main()
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "resolved"
    assert report["return_spread"] == pytest.approx(-0.05)
    assert report["decision_status"] == "requested_cutoff_not_proof_of_prediction"
    assert set(tmp_path.iterdir()) == before


@pytest.fixture
def baseline_inputs():
    asset, benchmark = listing(1), listing(2, "XNAS")
    decisions = [
        DECISION,
        datetime(2025, 2, 20, 12, tzinfo=UTC),
        datetime(2025, 4, 1, 12, tzinfo=UTC),
        datetime(2025, 6, 2, 12, tzinfo=UTC),
        datetime(2025, 8, 1, 12, tzinfo=UTC),
    ]
    asset_rows = []
    benchmark_rows = []
    for decision, end_level in zip(decisions, (110, 500, 130, 50, 150), strict=True):
        first = decision.date() + timedelta(days=1)
        sessions = session_closes("XNYS", first, first + timedelta(days=60))[:22]
        batch = [
            ReturnObservation(
                session=day,
                available_at=close + timedelta(hours=1),
                level=100,
                evidence=f"synthetic-{day}",
            )
            for day, close in sessions
        ]
        benchmark_rows.extend(batch)
        asset_rows.extend(batch[:-1])
        if end_level != 50:  # Leave one mature holdout window without its endpoint.
            asset_rows.append(batch[-1].model_copy(update={"level": float(end_level)}))
    a = series(asset, 100).model_copy(update={"observations": tuple(asset_rows)})
    b = series(benchmark, 100).model_copy(update={"observations": tuple(benchmark_rows)})
    second = label(a, b, decision_at=decisions[1], as_of=decisions[2])
    boundary = datetime.fromisoformat(str(second["label_freeze"]))
    return asset, benchmark, a, b, decisions, boundary


def test_cli_baselines_use_strict_freeze_and_pair_errors(
    baseline_inputs, tmp_path, monkeypatch, capsys
) -> None:
    import json
    import sys

    from quant_platform.data.registry import ReferenceListing, Registry
    from quant_platform.domain.instruments import AssetClass
    from scripts import inspect_return_label

    asset, benchmark, a, b, decisions, boundary = baseline_inputs
    registry = Registry(tmp_path / "registry.sqlite")
    registry.register(ReferenceListing(asset, AssetClass.EQUITY))
    registry.register(ReferenceListing(benchmark, AssetClass.ETF))
    asset_path, benchmark_path = tmp_path / "asset.json", tmp_path / "benchmark.json"
    asset_path.write_text(a.model_dump_json())
    benchmark_path.write_text(b.model_dump_json())
    before = set(tmp_path.iterdir())
    argv = [
        "inspect_return_label",
        "--data",
        str(tmp_path),
        "--asset",
        str(asset_path),
        "--benchmark",
        str(benchmark_path),
        "--as-of",
        decisions[-1].isoformat(),
        "--holdout-start",
        boundary.isoformat(),
        "--include-momentum",
        "--horizon",
        "21",
    ]
    for decision in reversed(decisions):
        argv.extend(("--decision-at", decision.isoformat()))
    monkeypatch.setattr(sys, "argv", argv)
    inspect_return_label.main()
    report = json.loads(capsys.readouterr().out)
    assert report["training_resolved"] == report["holdout_resolved"] == 1
    assert report["paired_samples"] == 1
    assert report["historical_mean"] == pytest.approx(0.10)
    assert report["zero_mae"] == pytest.approx(0.30)
    assert report["historical_mean_mae"] == pytest.approx(0.20)
    assert report["momentum_comparison"]["paired_samples"] == 0
    rows = report["rows"]
    assert [row["status"] for row in rows] == [
        "resolved",
        "freeze_not_before_holdout",
        "resolved",
        "incomplete_coverage",
        "pending_freeze",
    ]
    assert rows[1]["label_sha256"] is None
    assert (
        rows[2]["label_sha256"]
        == label(a, b, decision_at=decisions[2], as_of=decisions[-1])["content_sha256"]
    )
    assert set(tmp_path.iterdir()) == before


def test_baseline_rejects_overlapping_holdout_and_reports_empty_training(
    baseline_inputs,
) -> None:
    from quant_platform.return_baselines import replay_return_baselines

    asset, benchmark, a, b, decisions, boundary = baseline_inputs
    kwargs = dict(holdout_start=boundary, as_of=decisions[-1], horizon=21)
    with pytest.raises(ValueError, match="must not overlap"):
        replay_return_baselines(
            asset,
            benchmark,
            a,
            b,
            decisions=[decisions[0], decisions[2], decisions[2] + timedelta(days=1)],
            **kwargs,
        )
    report = replay_return_baselines(asset, benchmark, a, b, decisions=decisions[1:], **kwargs)
    assert report["holdout_resolved"] == 1
    assert report["paired_samples"] == 0
    assert report["historical_mean"] is report["zero_mae"] is report["historical_mean_mae"] is None


def test_plan_only_and_checked_replay(baseline_inputs, tmp_path, monkeypatch, capsys) -> None:
    import json
    import sys

    from quant_platform.data.registry import ReferenceListing, Registry
    from quant_platform.domain.instruments import AssetClass
    from scripts import inspect_return_label

    asset, benchmark, a, b, decisions, boundary = baseline_inputs
    registry = Registry(tmp_path / "registry.sqlite")
    registry.register(ReferenceListing(asset, AssetClass.EQUITY))
    registry.register(ReferenceListing(benchmark, AssetClass.ETF))
    base = [
        "inspect_return_label",
        "--data",
        str(tmp_path),
        "--horizon",
        "21",
        "--holdout-start",
        boundary.isoformat(),
    ]
    plan_args = [
        "--plan-only",
        "--asset-listing",
        str(asset.listing_id),
        "--benchmark-listing",
        str(benchmark.listing_id),
        "--dataset",
        a.dataset,
    ]
    decision_args = []
    for day in reversed(decisions):
        offset_day = day.astimezone(timezone(timedelta(hours=-8)))
        decision_args.extend(("--decision-at", offset_day.isoformat()))
    before = set(tmp_path.iterdir())
    monkeypatch.setattr(sys, "argv", [*base, *plan_args, *decision_args])
    inspect_return_label.main()
    plan = json.loads(capsys.readouterr().out)
    windows = plan["windows"]
    assert len(windows[0]["session_closes"]) == 22
    assert windows[0]["eligible_for_training"]
    assert windows[1]["label_freeze"] == boundary.isoformat()
    assert not windows[1]["eligible_for_training"]
    assert windows[2]["partition"] == "holdout"
    assert set(tmp_path.iterdir()) == before

    asset_path, benchmark_path = tmp_path / "asset.json", tmp_path / "benchmark.json"
    asset_path.write_text(a.model_dump_json())
    benchmark_path.write_text(b.model_dump_json())
    replay_args = [
        *base,
        "--asset",
        str(asset_path),
        "--benchmark",
        str(benchmark_path),
        "--as-of",
        decisions[-1].isoformat(),
        "--expect-plan-sha256",
        plan["plan_sha256"],
    ]
    for day in decisions:
        replay_args.extend(("--decision-at", day.isoformat()))
    monkeypatch.setattr(sys, "argv", replay_args)
    inspect_return_label.main()
    report = json.loads(capsys.readouterr().out)
    assert report["plan_sha256"] == plan["plan_sha256"]
    assert report["rows"][0]["entry_close"] == windows[0]["session_closes"][0]

    monkeypatch.setattr(sys, "argv", [*replay_args, "--coverage-only"])
    inspect_return_label.main()
    coverage = json.loads(capsys.readouterr().out)
    assert coverage["plan_sha256"] == plan["plan_sha256"]
    assert "historical_mean" not in coverage
    rows = coverage["rows"]
    assert [row["status"] for row in rows] == [
        "complete_coverage",
        "freeze_not_before_holdout",
        "complete_coverage",
        "incomplete_coverage",
        "pending_freeze",
    ]
    assert rows[3]["asset_missing"] == [rows[3]["exit_close"][:10]]
    assert all(row["return_spread"] is row["label_sha256"] is None for row in rows)

    monkeypatch.setattr(sys, "argv", [*replay_args, "--include-momentum"])
    with pytest.raises(SystemExit, match="2"):
        inspect_return_label.main()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Replay design does not match" in captured.err

    monkeypatch.setattr(sys, "argv", [*replay_args, "--fit-momentum"])
    with pytest.raises(SystemExit, match="2"):
        inspect_return_label.main()
    assert "Replay design does not match" in capsys.readouterr().err
    monkeypatch.setattr(sys, "argv", [*base, *plan_args, *decision_args, "--fit-momentum"])
    inspect_return_label.main()
    fitted_plan = json.loads(capsys.readouterr().out)
    assert fitted_plan["momentum_model"]["slope_penalty"] == 0.01
    fitted_args = replay_args.copy()
    fitted_args[fitted_args.index("--expect-plan-sha256") + 1] = fitted_plan["plan_sha256"]
    monkeypatch.setattr(sys, "argv", [*fitted_args, "--fit-momentum", "--coverage-only"])
    inspect_return_label.main()
    blinded = json.loads(capsys.readouterr().out)
    assert "momentum_model" not in blinded
    assert all("momentum" not in row for row in blinded["rows"])
    monkeypatch.setattr(sys, "argv", [*fitted_args, "--fit-momentum"])
    inspect_return_label.main()
    fitted = json.loads(capsys.readouterr().out)
    assert fitted["momentum_model"]["status"] == "insufficient_training"
    assert fitted["momentum_model"]["model_mae"] is None

    dataset_args = [*fitted_args, "--fit-momentum", "--dataset-only"]
    monkeypatch.setattr(sys, "argv", dataset_args)
    with pytest.raises(SystemExit, match="2"):
        inspect_return_label.main()
    assert "--dataset-only requires --expect-input-sha256" in capsys.readouterr().err
    monkeypatch.setattr(
        sys,
        "argv",
        [*fitted_args, "--fit-momentum", "--coverage-only", "--fingerprint-inputs"],
    )
    inspect_return_label.main()
    dataset_pin = json.loads(capsys.readouterr().out)["input_sha256"]
    monkeypatch.setattr(sys, "argv", [*dataset_args, "--expect-input-sha256", dataset_pin])
    inspect_return_label.main()
    dataset = json.loads(capsys.readouterr().out)
    assert dataset["method"] == "fixed_holdout_return_dataset_v1"
    assert dataset["plan_sha256"] == fitted_plan["plan_sha256"]
    assert dataset["input_sha256"] == dataset_pin
    assert "momentum_model" not in dataset
    assert "historical_mean" not in dataset
    assert all(
        "momentum" in row and "momentum_model_prediction" not in row for row in dataset["rows"]
    )
    assert dataset["rows"][3]["asset_missing"] == [rows[3]["exit_close"][:10]]
    assert dataset["rows"][-1]["return_spread"] is None

    uncertainty = "--include-uncertainty"
    monkeypatch.setattr(sys, "argv", [*base, *plan_args, *decision_args, uncertainty])
    with pytest.raises(SystemExit, match="2"):
        inspect_return_label.main()
    assert "requires --fit-momentum" in capsys.readouterr().err

    uncertainty_args = [*fitted_args, "--fit-momentum", uncertainty]
    monkeypatch.setattr(sys, "argv", uncertainty_args)
    with pytest.raises(SystemExit, match="2"):
        inspect_return_label.main()
    assert "requires --expect-input-sha256" in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", [*uncertainty_args, "--coverage-only"])
    with pytest.raises(SystemExit, match="2"):
        inspect_return_label.main()
    assert "Replay design does not match" in capsys.readouterr().err
    monkeypatch.setattr(
        sys, "argv", [*base, *plan_args, *decision_args, "--fit-momentum", uncertainty]
    )
    inspect_return_label.main()
    uncertainty_plan = json.loads(capsys.readouterr().out)
    assert uncertainty_plan["holdout_uncertainty"]["block_length_rows"] == 4
    digest_index = uncertainty_args.index("--expect-plan-sha256") + 1
    uncertainty_args[digest_index] = uncertainty_plan["plan_sha256"]
    monkeypatch.setattr(sys, "argv", [*uncertainty_args, "--coverage-only", "--fingerprint-inputs"])
    inspect_return_label.main()
    blinded_uncertainty = json.loads(capsys.readouterr().out)
    assert "momentum_model" not in blinded_uncertainty
    uncertainty_pin = blinded_uncertainty["input_sha256"]
    monkeypatch.setattr(sys, "argv", [*uncertainty_args, "--expect-input-sha256", uncertainty_pin])
    inspect_return_label.main()
    unblinded = json.loads(capsys.readouterr().out)["momentum_model"]["holdout_uncertainty"]
    assert unblinded["status"] == "insufficient_training"
    assert unblinded["planned_holdout_rows"] == 3
    assert unblinded["scored_pairs"] == 0
    assert unblinded["lower"] is unblinded["upper"] is None

    costs = ["--round-trip-cost-bps", "35", "10"]
    economic_args = [*fitted_args, "--fit-momentum", *costs]
    monkeypatch.setattr(sys, "argv", economic_args)
    with pytest.raises(SystemExit, match="2"):
        inspect_return_label.main()
    assert "requires --expect-input-sha256" in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", [*base, *plan_args, *decision_args, "--fit-momentum", *costs])
    inspect_return_label.main()
    economic_plan = json.loads(capsys.readouterr().out)
    assert economic_plan["holdout_economics"]["asset_one_way_bps"] == 35
    economic_args[digest_index] = economic_plan["plan_sha256"]
    monkeypatch.setattr(sys, "argv", [*economic_args, "--coverage-only", "--fingerprint-inputs"])
    inspect_return_label.main()
    blinded_economics = json.loads(capsys.readouterr().out)
    assert "holdout_economics" not in blinded_economics
    assert all("asset_return" not in row for row in blinded_economics["rows"])
    economic_pin = blinded_economics["input_sha256"]
    pinned_economics = [*economic_args, "--expect-input-sha256", economic_pin]
    monkeypatch.setattr(sys, "argv", pinned_economics)
    inspect_return_label.main()
    economic_report = json.loads(capsys.readouterr().out)["holdout_economics"]
    assert economic_report["status"] == "insufficient_training"
    assert economic_report["planned_holdout_rows"] == 3
    assert economic_report["scored_rows"] == 0

    changed_costs = pinned_economics.copy()
    changed_costs[changed_costs.index("--round-trip-cost-bps") + 1] = "36"
    monkeypatch.setattr(sys, "argv", changed_costs)
    with pytest.raises(SystemExit, match="2"):
        inspect_return_label.main()
    assert "Replay design does not match" in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", [*replay_args, "--coverage-only", "--fingerprint-inputs"])
    inspect_return_label.main()
    reviewed = json.loads(capsys.readouterr().out)
    assert "historical_mean" not in reviewed
    fingerprint = reviewed["input_sha256"]
    assert len(fingerprint) == 64
    pinned_args = [*replay_args, "--expect-input-sha256", fingerprint]
    equivalent_cutoff = decisions[-1].astimezone(timezone(timedelta(hours=-8)))
    changed_args = pinned_args.copy()
    changed_args[changed_args.index("--as-of") + 1] = equivalent_cutoff.isoformat()
    monkeypatch.setattr(sys, "argv", changed_args)
    inspect_return_label.main()
    scored = json.loads(capsys.readouterr().out)
    assert scored["input_sha256"] == fingerprint
    assert scored["rows"] == report["rows"]

    changed_args[changed_args.index("--as-of") + 1] = (
        equivalent_cutoff + timedelta(seconds=1)
    ).isoformat()
    monkeypatch.setattr(sys, "argv", changed_args)
    with pytest.raises(SystemExit, match="2"):
        inspect_return_label.main()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Replay inputs do not match" in captured.err

    monkeypatch.setattr(sys, "argv", pinned_args)
    benchmark_path.write_text(benchmark_path.read_text() + "\n")
    with pytest.raises(SystemExit, match="2"):
        inspect_return_label.main()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Replay inputs do not match" in captured.err
    monkeypatch.setattr(sys, "argv", [*dataset_args, "--expect-input-sha256", dataset_pin])
    with pytest.raises(SystemExit, match="2"):
        inspect_return_label.main()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Replay inputs do not match" in captured.err
    assert set(tmp_path.iterdir()) == before | {asset_path, benchmark_path}


def test_preflight_rejects_overlapping_holdout_without_observations(baseline_inputs) -> None:
    from quant_platform.return_baselines import plan_return_baselines

    asset, benchmark, a, _, decisions, boundary = baseline_inputs
    with pytest.raises(ValueError, match="must not overlap"):
        plan_return_baselines(
            asset,
            benchmark,
            dataset=a.dataset,
            decisions=[decisions[0], decisions[2], decisions[2] + timedelta(days=1)],
            holdout_start=boundary,
            horizon=21,
        )


def test_momentum_replay_uses_decision_vintage_and_common_scoring_rows(baseline_inputs) -> None:
    from quant_platform.return_baselines import replay_return_baselines

    asset, benchmark, a, b, decisions, boundary = baseline_inputs
    decision = decisions[2]
    sessions = session_closes("XNYS", decision.date() - timedelta(days=60), decision.date())
    completed = [(day, close) for day, close in sessions if close <= decision][-22:]
    history = tuple(
        ReturnObservation(session=day, available_at=decision, level=100, evidence="synthetic")
        for day, _ in completed
    )
    endpoint = history[-1].model_copy(update={"level": 120.0})
    revised = endpoint.model_copy(
        update={"level": 300.0, "available_at": decision + timedelta(minutes=1)}
    )
    next_window = decisions[3].date() + timedelta(days=1)
    next_end = session_closes("XNYS", next_window, next_window + timedelta(days=60))[21][0]
    missing_endpoint = next(row for row in b.observations if row.session == next_end)
    asset_history = (*a.observations, *history[:-1], revised, missing_endpoint)
    a = a.model_copy(update={"observations": (*asset_history, endpoint)})
    b = b.model_copy(update={"observations": (*b.observations, *history)})
    kwargs = dict(decisions=decisions, holdout_start=boundary, as_of=decisions[-1], horizon=21)
    report = replay_return_baselines(asset, benchmark, a, b, include_momentum=True, **kwargs)
    assert report["paired_samples"] == report["holdout_resolved"] == 2
    comparison = report["momentum_comparison"]
    assert comparison["paired_samples"] == comparison["holdout_feature_available"] == 1
    assert comparison["zero_mae"] == pytest.approx(0.30)
    assert comparison["historical_mean_mae"] == pytest.approx(0.20)
    assert comparison["momentum_mae"] == pytest.approx(0.10)
    feature = report["rows"][2]["momentum"]
    assert feature["last_close"] == completed[-1][1].isoformat()
    assert feature["asset_observations"][-1] == endpoint.model_dump(mode="json")
    assert report["rows"][3]["momentum"]["status"] == "incomplete_coverage"
    assert "momentum_comparison" not in replay_return_baselines(asset, benchmark, a, b, **kwargs)

    late_only = a.model_copy(update={"observations": asset_history})
    report = replay_return_baselines(
        asset, benchmark, late_only, b, include_momentum=True, **kwargs
    )
    assert report["rows"][2]["momentum"]["asset_missing"] == [endpoint.session.isoformat()]
    assert report["momentum_comparison"]["paired_samples"] == 0

    conflict = endpoint.model_copy(update={"level": 121.0})
    ambiguous = a.model_copy(update={"observations": (*a.observations, conflict)})
    report = replay_return_baselines(
        asset, benchmark, ambiguous, b, include_momentum=True, **kwargs
    )
    assert report["rows"][2]["momentum"]["status"] == "conflicting_versions"
    assert report["momentum_comparison"]["paired_samples"] == 0
    assert report["momentum_comparison"]["momentum_mae"] is None


def test_momentum_fit_uses_only_causal_training_pairs_and_common_holdout() -> None:
    from quant_platform.return_baselines import replay_return_baselines
    from quant_platform.return_labels import LABEL_FREEZE_DELAY, forward_return_sessions

    asset, benchmark = listing(1), listing(2, "XNAS")
    decisions = [
        datetime(year, month, 2, 12, tzinfo=UTC)
        for year, month in [(2024, 1), (2024, 4), (2024, 7), (2024, 10), (2025, 1), (2025, 4)]
    ]
    asset_rows: list[ReturnObservation] = []
    benchmark_rows: list[ReturnObservation] = []
    boundary_window = forward_return_sessions(
        asset, benchmark, decision_at=decisions[3], horizon=21
    )
    boundary = boundary_window[-1][1] + LABEL_FREEZE_DELAY
    for i, (decision, trailing_level, exit_level) in enumerate(
        zip(decisions, (90, 100, 110, 140, 105, 100), (100, 120, 140, 500, 130, 200), strict=True)
    ):
        past = session_closes("XNYS", decision.date() - timedelta(days=60), decision.date())
        completed = [(day, close) for day, close in past if close < decision][-22:]
        history = [
            ReturnObservation(session=day, available_at=decision, level=100, evidence="synthetic")
            for day, _ in completed
        ]
        benchmark_rows.extend(history)
        asset_rows.extend(history[:-1])
        if i != 5:
            endpoint = history[-1].model_copy(update={"level": float(trailing_level)})
            asset_rows.append(endpoint)
            asset_rows.append(
                endpoint.model_copy(
                    update={"level": 400.0, "available_at": decision + timedelta(seconds=1)}
                )
            )
        forward = forward_return_sessions(asset, benchmark, decision_at=decision, horizon=21)
        future = [
            ReturnObservation(
                session=day,
                available_at=close + timedelta(hours=1),
                level=100,
                evidence="synthetic",
            )
            for day, close in forward
        ]
        benchmark_rows.extend(future)
        asset_rows.extend(future[:-1])
        asset_rows.append(future[-1].model_copy(update={"level": float(exit_level)}))

    a = series(asset, 100).model_copy(update={"observations": tuple(asset_rows)})
    b = series(benchmark, 100).model_copy(update={"observations": tuple(benchmark_rows)})
    design = dict(
        decisions=decisions,
        holdout_start=boundary,
        as_of=decisions[-1] + timedelta(days=60),
        horizon=21,
        fit_momentum=True,
    )
    report = replay_return_baselines(asset, benchmark, a, b, **design)
    assert report["holdout_resolved"] == 2
    assert report["rows"][3]["status"] == "freeze_not_before_holdout"
    assert report["rows"][4]["momentum_model_prediction"] == pytest.approx(0.24)
    assert report["rows"][5]["momentum_model_prediction"] is None
    model = report["momentum_model"]
    assert model["training_pairs"] == 3
    assert model["paired_samples"] == model["holdout_jointly_available"] == 1
    assert model["slope"] == pytest.approx(0.8)
    assert model["zero_mae"] == pytest.approx(0.30)
    assert model["matched_mean_mae"] == pytest.approx(0.10)
    assert model["momentum_mae"] == pytest.approx(0.25)
    assert model["model_mae"] == pytest.approx(0.06)

    with_uncertainty = replay_return_baselines(
        asset, benchmark, a, b, **design, include_uncertainty=True
    )
    uncertainty = with_uncertainty["momentum_model"]["holdout_uncertainty"]
    assert uncertainty["status"] == "incomplete_holdout"
    assert uncertainty["planned_holdout_rows"] == 2
    assert uncertainty["scored_pairs"] == 1
    assert uncertainty["mean_mae_gain"] == pytest.approx(0.04)
    assert uncertainty["lower"] is uncertainty["upper"] is None
    assert "holdout_uncertainty" not in model

    with_economics = replay_return_baselines(
        asset, benchmark, a, b, **design, round_trip_costs=RoundTripCosts(100, 0)
    )
    economics = with_economics["holdout_economics"]
    assert economics["status"] == "incomplete_holdout"
    assert economics["scored_rows"] == 1
    assert economics["mean_net_excess_return"] is None
    first, second = economics["rows"]
    assert first["selected_leg"] == "asset"
    assert first["net_excess_return"] == pytest.approx(1.30 * 0.99 / 1.01 - 1)
    assert first["strategy_turnover"] == pytest.approx(2.30 / 1.01)
    assert second["status"] == "missing_prediction"

    dataset = replay_return_baselines(asset, benchmark, a, b, **design, dataset_only=True)
    rows = dataset["rows"]
    assert len(rows) == len(decisions)
    assert rows[0]["momentum"]["return_spread"] == pytest.approx(-0.10)
    assert rows[3]["momentum"]["return_spread"] == pytest.approx(0.40)
    assert rows[3]["status"] == "freeze_not_before_holdout"
    assert rows[3]["return_spread"] is rows[3]["label_sha256"] is None
    assert rows[4]["label_sha256"] == report["rows"][4]["label_sha256"]
    assert rows[4]["return_spread"] == pytest.approx(0.30)
    assert rows[5]["momentum"]["return_spread"] is None
    assert rows[5]["return_spread"] == pytest.approx(1.0)


def test_paired_block_interval_preserves_order_and_abstains_on_gaps() -> None:
    from quant_platform.return_baselines import _holdout_uncertainty

    clustered = [0.02] * 12 + [-0.01] * 12
    report = _holdout_uncertainty(clustered, 24, fitted=True)
    assert report == _holdout_uncertainty(clustered, 24, fitted=True)
    assert report["status"] == "estimated"
    assert report["mean_mae_gain"] == pytest.approx(0.005)
    assert report["lower"] == pytest.approx(-0.005)
    assert report["upper"] == pytest.approx(0.015)
    alternating = _holdout_uncertainty([0.02, -0.01] * 12, 24, fitted=True)
    assert alternating["lower"] == alternating["upper"] == pytest.approx(0.005)
    assert _holdout_uncertainty(clustered, 25, fitted=True)["status"] == "incomplete_holdout"
    short = _holdout_uncertainty(clustered[:-1], 23, fitted=True)
    assert short["status"] == "insufficient_holdout"
    assert short["lower"] is short["upper"] is None
    with pytest.raises(ValueError, match="Nonfinite"):
        _holdout_uncertainty([float("inf")], 1, fitted=True)


@pytest.mark.parametrize("invalid_cost", [-1, 10_000, 3.5, True])
def test_round_trip_costs_reject_invalid_rates(invalid_cost) -> None:
    with pytest.raises(ValueError, match="whole basis points"):
        RoundTripCosts(0, invalid_cost)


def test_holdout_economics_compares_matched_round_trips() -> None:
    rows = [
        {
            "decision_at": "first",
            "momentum_model_prediction": 0.01,
            "asset_return": 0.01,
            "benchmark_return": 0.0,
        },
        {
            "decision_at": "second",
            "momentum_model_prediction": 0.0,
            "asset_return": 0.40,
            "benchmark_return": -0.10,
        },
    ]
    report = holdout_economics(RoundTripCosts(100, 5), rows, fitted=True)
    assert report["status"] == "scored"
    first, second = report["rows"]
    assert first["strategy_net_return"] == pytest.approx(-0.01)
    assert first["benchmark_turnover"] == pytest.approx(2 / 1.0005)
    assert first["net_excess_return"] < 0
    assert second["selected_leg"] == "benchmark"
    assert second["net_excess_return"] == 0
    assert report["mean_net_excess_return"] == pytest.approx(first["net_excess_return"] / 2)
    rows[1]["asset_return"] = None
    report = holdout_economics(RoundTripCosts(100, 5), rows, fitted=True)
    assert report["rows"][1]["status"] == "missing_label"
    assert report["mean_net_excess_return"] is None
