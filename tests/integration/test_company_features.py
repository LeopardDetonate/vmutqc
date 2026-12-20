"""Financial features preserve actual knowledge, reporting periods and evidence."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from quant_platform import state_journal
from quant_platform.api import create_app
from quant_platform.cohort_financials import read_financial_capture
from quant_platform.company_features import financial_feature_batch, financial_features
from quant_platform.data.registry import ReferenceListing, Registry
from quant_platform.domain.instruments import AssetClass, InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency
from quant_platform.feature_snapshots import METHOD as CAPTURE_METHOD
from quant_platform.information import Information, InformationStore
from quant_platform.state_journal import StateRecord, record_state


def test_features_exact_period_and_vintage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "information.sqlite"
    instrument = InstrumentId(uuid4())
    listing = ListingId(uuid4())
    Registry(tmp_path / "registry.sqlite").register(
        ReferenceListing(
            Listing(listing, instrument, "TEST", "XNYS", Currency("USD")),
            AssetClass.EQUITY,
        )
    )

    class Clock(datetime):
        current = datetime(2026, 5, 1, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(state_journal, "datetime", Clock)
    assert financial_features(path, str(instrument), Clock.current)["status"] == "no_measurements"
    assert not path.exists()
    store = InformationStore(path)
    start, end = date(2026, 1, 1), date(2026, 4, 1)

    def put(
        metric,
        factor,
        value,
        *,
        currency="usd_millions",
        source="issuer",
        period_start=start,
        period_end=end,
    ):
        evidence = uuid4()
        store.append(
            [
                Information(
                    evidence,
                    source,
                    "Statement",
                    "",
                    "",
                    None,
                    Clock.current,
                    (listing,),
                    "routine",
                )
            ]
        )
        row = StateRecord(
            id=uuid4(),
            scope="company",
            entity=str(instrument),
            factor=factor,
            metric=metric,
            unit=currency,
            period_start=period_start,
            period_end=period_end,
            kind="objective",
            source=source,
            group=source,
            evidence_cluster=str(evidence),
            evidence=evidence,
            quote="Statement",
            value=value,
            confirmed=True,
        )
        assert record_state(path, row, (listing,)) == 1
        return str(evidence)

    evidence = put("revenue_contract_ex_tax", "demand_growth", 100.0)
    put("operating_income", "operational_efficiency", 20.0)
    put("net_income", "financial_strength", -10.0)
    put("operating_cash_flow", "financial_strength", 30.0, currency="cad_millions")
    put("operating_cash_flow", "financial_strength", 45.0, period_start=date(2025, 10, 1))
    put("total_assets", "financial_strength", 200.0, period_start=date(2026, 3, 31))
    put("total_liabilities", "financial_strength", 60.0, period_start=date(2026, 3, 31))
    put(
        "stockholders_equity",
        "financial_strength",
        140.0,
        period_start=date(2026, 3, 31),
        source="other",
    )
    old = Clock.current
    Clock.current = datetime(2026, 5, 2, tzinfo=UTC)
    put("revenue_contract_ex_tax", "demand_growth", 125.0)

    def quarter(cutoff):
        report = financial_features(path, str(instrument), cutoff)
        return next(
            p
            for p in report["periods"]
            if p["start"] == start.isoformat() and p["unit"] == "usd_millions"
        )

    original = quarter(old)
    assert original["measurements"]["revenue_contract_ex_tax"]["evidence"] == evidence
    assert original["ratios"] == {"operating_margin": 0.2, "net_margin": -0.1}
    assert quarter(Clock.current)["ratios"] == {"operating_margin": 0.16, "net_margin": -0.08}
    report = financial_features(path, str(instrument), Clock.current)
    instant = next(p for p in report["periods"] if p["start"] == "2026-03-31")
    assert instant["ratios"] == {"liabilities_to_assets": 0.3}
    put("revenue_contract_ex_tax", "demand_growth", 125.0, source="other")
    report = financial_features(path, str(instrument), Clock.current)
    assert report["conflicts"] == 1
    assert quarter(Clock.current)["ratios"] == {}
    assert quarter(old)["ratios"] == original["ratios"]

    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        response = client.get(
            f"/api/companies/{instrument}/financial-features", params={"as_of": old.isoformat()}
        )
        assert response.status_code == 200, response.text
        assert response.json() == financial_features(path, str(instrument), old)
        assert client.get(f"/api/companies/{uuid4()}/financial-features").status_code == 400

    # A batch preserves the single-company projection and explicit missingness.
    empty = InstrumentId(uuid4())
    Registry(tmp_path / "registry.sqlite").register(
        ReferenceListing(
            Listing(ListingId(uuid4()), empty, "EMPTY", "XNYS", Currency("USD")),
            AssetClass.EQUITY,
        )
    )
    batch = financial_feature_batch(tmp_path, (instrument, empty), old)
    assert batch["as_of"] == old.isoformat()
    assert batch["universe"] == "explicit_current_registry_not_historical"
    assert datetime.fromisoformat(batch["requested_at"]) >= old
    assert batch["companies"][str(instrument)] == financial_features(path, str(instrument), old)
    assert batch["companies"][str(empty)]["status"] == "no_measurements"
    capture_path = tmp_path / "capture.json"
    capture_path.write_text(
        json.dumps(
            {"method": CAPTURE_METHOD, "captured_at": datetime.now(UTC).isoformat(), "batch": batch}
        )
    )
    capture, _ = read_financial_capture(capture_path)
    assert capture.batch.companies[empty].status == "no_measurements"
    assert capture.batch.companies[instrument].status == "complete"

    from scripts.inspect_financial_features import coverage_only

    coverage = coverage_only(batch)
    assert coverage["requested_companies"] == 2
    assert coverage["companies_with_any_ratio"] == 1
    assert coverage["companies_by_ratio"] == {
        "liabilities_to_assets": 1,
        "net_margin": 1,
        "operating_margin": 1,
    }
    assert coverage["companies_by_measurement"]["operating_cash_flow"] == 1
    assert coverage["companies_by_measurement"]["revenue_contract_ex_tax"] == 1
    assert str(instrument) not in str(coverage) and evidence not in str(coverage)
    repeated = financial_feature_batch(tmp_path, (empty, instrument), old)
    assert repeated["content_sha256"] == batch["content_sha256"]
    later = financial_feature_batch(tmp_path, (instrument, empty), Clock.current)
    assert later["content_sha256"] != batch["content_sha256"]
    assert later["companies"][str(instrument)]["conflicts"] == 1
    assert list(batch["companies"]) == sorted((str(instrument), str(empty)))

    # The alternate exact concept never fills the existing contract-revenue ratios.
    Clock.current = datetime(2026, 5, 3, tzinfo=UTC)
    put("reported_revenues", "demand_growth", 150.0)
    put("operating_cash_flow", "financial_strength", 30.0)
    assert quarter(Clock.current)["ratios"] == {
        "operating_income_to_reported_revenues": 20.0 / 150.0,
        "net_income_to_reported_revenues": -10.0 / 150.0,
        "operating_cash_flow_to_reported_revenues": 0.2,
    }
    assert quarter(old)["ratios"] == original["ratios"]
    Clock.current = datetime(2026, 5, 4, tzinfo=UTC)
    put("reported_revenues", "demand_growth", 0.0)
    assert quarter(Clock.current)["ratios"] == {}


def test_batch_bounds_and_read_only(tmp_path: Path) -> None:
    instrument = InstrumentId(uuid4())
    registry = Registry(tmp_path / "registry.sqlite")
    registry.register(
        ReferenceListing(
            Listing(ListingId(uuid4()), instrument, "TEST", "XNYS", Currency("USD")),
            AssetClass.EQUITY,
        )
    )
    fund = InstrumentId(uuid4())
    registry.register(
        ReferenceListing(
            Listing(ListingId(uuid4()), fund, "FUND", "XNYS", Currency("USD")),
            AssetClass.ETF,
        )
    )
    now = datetime.now(UTC)
    for invalid in (
        (),
        (instrument, instrument),
        tuple(InstrumentId(uuid4()) for _ in range(21)),
    ):
        with pytest.raises(ValueError, match="distinct"):
            financial_feature_batch(tmp_path, invalid, now)
    for unknown in (fund, InstrumentId(uuid4())):
        with pytest.raises(ValueError, match="registered equity"):
            financial_feature_batch(tmp_path, (unknown,), now)
    with pytest.raises(ValueError, match="future"):
        financial_feature_batch(tmp_path, (instrument,), now + timedelta(days=1))
    with pytest.raises(ValueError, match="timezone-aware"):
        financial_feature_batch(tmp_path, (instrument,), now.replace(tzinfo=None))
    report = financial_feature_batch(tmp_path, (instrument,), now)
    assert report["companies"][str(instrument)]["status"] == "no_measurements"
    assert not (tmp_path / "information.sqlite").exists()


def test_automatic_registry_coverage(tmp_path: Path) -> None:
    import json
    from dataclasses import asdict

    from quant_platform.data.objective_sources import PREFIX, Configuration
    from quant_platform.operations import Operations
    from scripts.inspect_financial_features import registry_coverage

    now = datetime.now(UTC)
    empty = registry_coverage(tmp_path, now)
    assert empty["registered_equities"] == empty["requested_companies"] == 0
    assert not empty["registry_present"] and not list(tmp_path.iterdir())
    registry = Registry(tmp_path / "registry.sqlite")
    ids = sorted((InstrumentId(uuid4()) for _ in range(21)), key=str)
    for index, instrument in enumerate(ids):
        registry.register(
            ReferenceListing(
                Listing(ListingId(uuid4()), instrument, f"TEST{index}", "XNYS", Currency("USD")),
                AssetClass.EQUITY,
            )
        )
    listing = ListingId(uuid4())
    registry.register(
        ReferenceListing(
            Listing(listing, ids[-1], "OTHER", "XNAS", Currency("USD")), AssetClass.EQUITY
        )
    )
    registry.register(
        ReferenceListing(
            Listing(ListingId(uuid4()), InstrumentId(uuid4()), "FUND", "XNYS", Currency("USD")),
            AssetClass.ETF,
        )
    )
    ops = Operations(tmp_path / "operations.sqlite")
    ops.set_setting(
        PREFIX + "test", json.dumps(asdict(Configuration(True, str(listing), str(ids[-1]))))
    )
    first = registry_coverage(tmp_path, now)
    last = registry_coverage(tmp_path, now, 20)
    assert first["registered_equities"] == 21 and first["requested_companies"] == 20
    assert first["has_more"] and not last["has_more"]
    assert first["statuses"] == {"no_measurements": 20}
    assert last["statuses"] == {"no_measurements": 1}
    assert first["current_equities_with_enabled_fact_schedule"] == 1
    assert first["selected_equities_with_enabled_fact_schedule"] == 0
    assert last["selected_equities_with_enabled_fact_schedule"] == 1
    assert all(str(i) not in str(first) + str(last) for i in ids)
    assert not (tmp_path / "information.sqlite").exists()
    with pytest.raises(ValueError, match="Offset"):
        registry_coverage(tmp_path, now, 21)
    with pytest.raises(ValueError, match="future"):
        registry_coverage(tmp_path, now + timedelta(days=1))
