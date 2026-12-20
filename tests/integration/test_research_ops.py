# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Headless controls and prospective captures reuse local state, never infer rights."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from quant_platform.backups import backup_local
from quant_platform.data.objective_sources import configurations
from quant_platform.data.registry import ReferenceListing, Registry
from quant_platform.data.source_catalog import seeds
from quant_platform.domain.instruments import AssetClass, InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency
from quant_platform.feature_snapshots import capture_due, configure_cohort, configured_cohort
from quant_platform.operations import Operations
from scripts import research_ops


def add_equity(data: Path, symbol: str) -> Listing:
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), symbol, "XNYS", Currency("USD"))
    Registry(data / "registry.sqlite").register(ReferenceListing(listing, AssetClass.EQUITY))
    return listing


def test_cli_explicit_configuration(tmp_path, monkeypatch, capsys):
    data, artifacts = tmp_path / "data", tmp_path / "artifacts"

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["research_ops", "--data", str(data), *args])
        research_ops.main()
        return json.loads(capsys.readouterr().out)

    assert research_ops.status(data, artifacts)["objective_sources"] == []
    assert not data.exists() and not artifacts.exists()
    assert run("equities") == []
    assert run("search", "V39079")["matches"] == 1
    assert not data.exists()
    source = next(s for s in seeds() if s.kind == "sec")
    listing = add_equity(data, "TEST")
    with pytest.raises(SystemExit):
        run("route", source.id, str(listing.listing_id))
    assert not (data / "operations.sqlite").exists()
    run("route", source.id, str(listing.listing_id), "--confirm")
    assert run("enable", source.id, "--confirm")["enabled"]
    ops = Operations(data / "operations.sqlite", read_only=True)
    assert configurations(ops.settings())[source.id].enabled
    other = add_equity(data, "OTHER")
    with pytest.raises(SystemExit):
        run("route", source.id, str(other.listing_id), "--confirm")
    assert research_ops.status(data, artifacts)["objective_sources"][0]["identity_matches"]
    summary = run("status", "--coverage-only")
    assert summary["enabled_identity_matches"] == 1
    assert source.id not in str(summary) and str(listing.listing_id) not in str(summary)
    assert run("pause", source.id, "--confirm")["enabled"] is False
    with pytest.raises(SystemExit):
        run("fetch", source.id, "--confirm")
    assert ops.catalog_attempts("objective." + source.id) == []
    assert run("enable-snapshots", "--all-current", "--confirm")["companies"] == 2
    assert set(configured_cohort(ops.settings())) == {listing.instrument_id, other.instrument_id}
    assert run("pause-snapshots", "--confirm")["enabled"] is False


def test_capture_immutable_actual_cutoff_fixed_cohort_and_backup(tmp_path):
    data, artifacts = tmp_path / "data", tmp_path / "artifacts"
    first = add_equity(data, "FIRST")
    ops = Operations(data / "operations.sqlite")
    assert capture_due(data, artifacts, ops) == "Paused"
    assert not artifacts.exists()
    configure_cohort(data, (first.instrument_id,))
    second = add_equity(data, "SECOND")
    before = datetime.now(UTC)
    assert capture_due(data, artifacts, ops) == "Captured prospective financial features"
    files = list((artifacts / "financial-snapshots").glob("*.json"))
    assert len(files) == 1
    raw = files[0].read_bytes()
    report = json.loads(raw)
    batch = report["batch"]
    assert before <= datetime.fromisoformat(batch["as_of"]) <= datetime.now(UTC)
    assert datetime.fromisoformat(report["captured_at"]) >= datetime.fromisoformat(batch["as_of"])
    assert set(batch["companies"]) == {str(first.instrument_id)}
    assert batch["companies"][str(first.instrument_id)]["status"] == "no_measurements"
    assert files[0].stat().st_mode & 0o777 == 0o600
    assert not (data / "information.sqlite").exists()
    configure_cohort(data, (second.instrument_id,))
    assert capture_due(data, artifacts, ops) == "Already captured for UTC day"
    assert files[0].read_bytes() == raw
    configure_cohort(data, ())
    assert capture_due(data, artifacts, ops) == "Paused"
    with pytest.raises(ValueError):
        configure_cohort(data, (InstrumentId(uuid4()),))
    (files[0].parent / "abcd-ef-gh.json").write_text("not a dated capture")
    name = backup_local(data, artifacts)
    assert name is not None
    copied = data / "backups" / name / "artifacts" / files[0].relative_to(artifacts)
    assert copied.read_bytes() == raw
    assert not (copied.parent / "abcd-ef-gh.json").exists()


def test_worker_captures_only_enabled_cohort(tmp_path, monkeypatch):
    from quant_platform.worker import tick

    monkeypatch.delenv("ALPHA_VANTAGE_API_KEY", raising=False)
    data, artifacts = tmp_path / "data", tmp_path / "artifacts"
    listing = add_equity(data, "TEST")
    tick(data, artifacts)
    assert not (artifacts / "financial-snapshots").exists()
    configure_cohort(data, (listing.instrument_id,))
    tick(data, artifacts)
    assert len(list((artifacts / "financial-snapshots").glob("*.json"))) == 1
    tick(data, artifacts)
    assert len(list((artifacts / "financial-snapshots").glob("*.json"))) == 1
    assert research_ops.status(data, artifacts)["snapshot_status"] == "Already captured for UTC day"
