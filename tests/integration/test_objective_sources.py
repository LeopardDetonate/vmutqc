# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from quant_platform.api import create_app
from quant_platform.data import objective_sources as obj
from quant_platform.data.registry import ReferenceListing, Registry
from quant_platform.data.source_catalog import seeds
from quant_platform.data.source_routes import configure_route
from quant_platform.domain.instruments import AssetClass, InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency
from quant_platform.information import Information, InformationStore
from quant_platform.operations import Operations
from quant_platform.state_journal import StateRecord, journal, record_state, reputation, resolve_due

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def equity(data: Path, symbol: str):
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), symbol, "XNYS", Currency("USD"))
    Registry(data / "registry.sqlite").register(ReferenceListing(listing, AssetClass.EQUITY))
    return listing


def test_objective_schedule_explicit_identity_and_pause(tmp_path):
    source = next(s for s in seeds() if s.kind == "sec")
    listing = equity(tmp_path, "ABC")
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        url = f"/api/sources/{source.id}/objectives"
        body = {"enabled": True, "confirmed": True}
        assert client.post(url, json=body).status_code == 403
        assert client.post(url, headers=HEADERS, json=body).status_code == 400
        configure_route(tmp_path, source.id, listing.listing_id, False)
        assert client.post(url, headers=HEADERS, json=body).status_code == 200
        response = client.get("/api/sources?state=facts").json()
        assert response["objective_scheduled"] == 1 and response["matched"] == 1
        assert response["sources"][0]["id"] == source.id
        assert response["sources"][0]["objective_route_status"] == "route_present"
        assert response["sources"][0]["objective_listing"] == str(listing.listing_id)
        assert response["sources"][0]["objective_configured"] is True
        configure_route(tmp_path, source.id, equity(tmp_path, "DEF").listing_id, False)
        assert client.post(url, headers=HEADERS, json=body).status_code == 400
        changed = client.get("/api/sources?state=facts").json()["sources"][0]
        assert changed["objective_route_status"] == "identity_changed"
        assert changed["objective_listing"] == str(listing.listing_id)
        ops = Operations(tmp_path / "operations.sqlite")
        obj.refresh_due(tmp_path, ops)  # no network when identity has changed
        assert "Blocked" in ops.settings()[f"public.catalog.source.{obj.attempt_id(source)}.status"]
        assert client.post(url, headers=HEADERS, json=body | {"enabled": False}).status_code == 200
        assert not obj.configurations(ops.settings())[source.id].enabled
        assert client.get(f"/api/sources/{source.id}/objective-attempts").json()["attempts"] == []


def test_policy_schedule_and_revisions(tmp_path, monkeypatch):
    source = next(s for s in seeds() if s.url == obj.ARCHIVE_URL)
    obj.configure(tmp_path, source.id, True)
    ops = Operations(tmp_path / "operations.sqlite")
    day = datetime.now(UTC).date() - timedelta(days=2)
    raw = {
        "seriesDetail": {"V39079": {}},
        "observations": [
            {"d": day.isoformat(), "V39079": {"v": "2.5"}},
        ],
    }

    def fetch(url, **_):
        assert url.endswith("V39079/json?recent=10")
        return json.dumps(raw).encode()

    monkeypatch.setattr(obj, "fetch_bytes", fetch)
    obj.refresh_due(tmp_path, ops)
    path = tmp_path / "information.sqlite"
    first_cutoff = datetime.now(UTC)
    first = journal(path, first_cutoff)["records"]
    assert len(first) == 1 and first[0]["value"] == 2.5
    assert first[0]["entity"] == "canada" and first[0]["kind"] == "objective"
    for value, expected in (("2.5", 1), ("2.75", 2), ("2.5", 3)):
        raw["observations"][0]["V39079"]["v"] = value
        for key in (
            f"public.catalog.source.{obj.attempt_id(source)}.attempt",
            "public.catalog.host.boc.attempt",
        ):
            ops.set_setting(key, "2000-01-01T00:00:00+00:00")
        obj.refresh_due(tmp_path, ops)
        assert len(journal(path, datetime.now(UTC))["records"]) == expected
    assert journal(path, first_cutoff)["records"] == first
    assert len(ops.catalog_attempts(obj.attempt_id(source))) == 4


def test_company_facts_match_future_label_freeze_and_no_backdating(tmp_path, monkeypatch):
    # Use an artificial clock for the complete claim-to-objective lifecycle.
    from quant_platform import state_journal

    class Clock(datetime):
        current = datetime(2026, 1, 1, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(state_journal, "datetime", Clock)
    monkeypatch.setattr(obj, "datetime", Clock)
    monkeypatch.setenv("SEC_USER_AGENT", "Test contact test@example.org")
    listing = equity(tmp_path, "ABC")
    source = next(s for s in seeds() if s.kind == "sec")
    configure_route(tmp_path, source.id, listing.listing_id, False)
    obj.configure(tmp_path, source.id, True)
    path = tmp_path / "information.sqlite"
    evidence = uuid4()
    InformationStore(path).append(
        [
            Information(
                evidence,
                "analyst",
                "Net income will be USD 90 million",
                "",
                "",
                Clock.current,
                Clock.current,
                (listing.listing_id,),
                "routine",
            )
        ]
    )
    claim = StateRecord(
        id=uuid4(),
        scope="company",
        entity=str(listing.instrument_id),
        factor="financial_strength",
        metric="net_income",
        unit="usd_millions",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 4, 1),
        kind="claim",
        source="analyst",
        group="analyst",
        evidence_cluster="original",
        evidence=evidence,
        quote="Net income will be USD 90 million",
        value=90,
        authored_at=Clock.current,
        confirmed=True,
    )
    assert claim.freeze().date() == date(2026, 7, 30)
    assert record_state(path, claim, (listing.listing_id,)) == 1
    Clock.current = datetime(2026, 5, 15, tzinfo=UTC)
    cik = int(source.url.rsplit("CIK", 1)[1].removesuffix(".json"))
    payload = {
        "cik": cik,
        "facts": {
            "us-gaap": {
                "NetIncomeLoss": {
                    "units": {
                        "USD": [
                            {
                                "start": "2026-01-01",
                                "end": "2026-03-31",
                                "val": 100_000_000,
                                "form": "10-Q",
                                "filed": "2026-05-10",
                                "accn": "0000000123-26-000001",
                            },
                        ]
                    }
                }
            }
        },
    }

    def fetch(url, **_):
        assert url.endswith(f"companyfacts/CIK{cik:010d}.json")
        return json.dumps(payload).encode()

    monkeypatch.setattr(obj, "fetch_bytes", fetch)
    obj.refresh_due(tmp_path, Operations(tmp_path / "operations.sqlite"))
    assert len(journal(path, datetime(2026, 5, 14, tzinfo=UTC))["records"]) == 1
    assert resolve_due(path) == 0
    Clock.current = datetime(2026, 7, 30, tzinfo=UTC)
    assert resolve_due(path) == 1
    rows = {r["kind"]: r for r in journal(path, Clock.current)["records"]}
    assert rows["objective"]["value"] == 100
    assert rows["claim"]["status"] == "objective"
    assert rows["claim"]["evaluation"]["error"]["absolute_error"] == 10
    assert reputation(path, "analyst", Clock.current)["groups"][0]["delay_days"] == 120
    assert len(journal(path, Clock.current, kind="objective")["records"]) == 1
    assert len(journal(path, Clock.current, kind="claim")["records"]) == 1


def test_missing_sec_contact_does_not_reserve_or_block_policy(tmp_path, monkeypatch):
    source = next(s for s in seeds() if s.kind == "sec")
    policy = next(s for s in seeds() if s.url == obj.ARCHIVE_URL)
    listing = equity(tmp_path, "ABC")
    configure_route(tmp_path, source.id, listing.listing_id, False)
    obj.configure(tmp_path, source.id, True)
    obj.configure(tmp_path, policy.id, True)
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    calls = []

    def fetch(url, **_):
        calls.append(url)
        day = datetime.now(UTC).date() - timedelta(days=2)
        return json.dumps(
            {
                "seriesDetail": {"V39079": {}},
                "observations": [{"d": day.isoformat(), "V39079": {"v": "2.5"}}],
            }
        ).encode()

    monkeypatch.setattr(obj, "fetch_bytes", fetch)
    ops = Operations(tmp_path / "operations.sqlite")
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        url = f"/api/sources/{source.id}/objective-refresh"
        blocked = client.post(url, headers=HEADERS, json={"confirmed": True})
        assert blocked.status_code == 400 and "SEC_USER_AGENT" in blocked.json()["detail"]
        assert not calls
        obj.refresh_due(tmp_path, ops)
        assert len(calls) == 1 and "V39079" in calls[0]
        assert ops.catalog_attempts(obj.attempt_id(source)) == []
        assert "public.catalog.host.sec.attempt" not in ops.settings()
        rows = client.get("/api/sources?state=facts").json()
        assert not rows["objective_runtime"]["backend_sec_contact_configured"]
        sec = next(row for row in rows["sources"] if row["id"] == source.id)
        assert sec["objective_status"] == obj.SEC_CONTACT_BLOCK
        monkeypatch.setenv("SEC_USER_AGENT", "Test contact test@example.org")
        rows = client.get("/api/sources?state=facts").json()
        assert rows["objective_runtime"]["backend_sec_contact_configured"]
        assert "test@example.org" not in json.dumps(rows)


def test_manual_objective_refresh_uses_existing_confirmation_and_cooldown(tmp_path, monkeypatch):
    policy = next(s for s in seeds() if s.url == obj.ARCHIVE_URL)
    calls = []

    def fetch(url, **_):
        calls.append(url)
        day = datetime.now(UTC).date() - timedelta(days=2)
        return json.dumps(
            {
                "seriesDetail": {"V39079": {}},
                "observations": [{"d": day.isoformat(), "V39079": {"v": "2.5"}}],
            }
        ).encode()

    monkeypatch.setattr(obj, "fetch_bytes", fetch)
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        url = f"/api/sources/{policy.id}/objective-refresh"
        body = {"confirmed": True}
        assert client.post(url, json=body).status_code == 403
        assert client.post(url, headers=HEADERS, json=body).status_code == 400
        assert not list(tmp_path.iterdir())
        obj.configure(tmp_path, policy.id, True)
        assert client.post(url, headers=HEADERS, json=body).json() == {"inserted": 1}
        assert client.post(url, headers=HEADERS, json=body).status_code == 429
        ops = Operations(tmp_path / "operations.sqlite")
        obj.refresh_due(tmp_path, ops)
        assert len(calls) == 1
        assert len(ops.catalog_attempts(obj.attempt_id(policy))) == 1
        obj.configure(tmp_path, policy.id, False)
        assert client.post(url, headers=HEADERS, json=body).status_code == 400
        assert len(calls) == 1


def test_objective_failure_is_curated_and_retains_attempt(tmp_path, monkeypatch):
    policy = next(s for s in seeds() if s.url == obj.ARCHIVE_URL)
    obj.configure(tmp_path, policy.id, True)

    def fetch(*_, **__):
        raise ValueError("private provider error")

    monkeypatch.setattr(obj, "fetch_bytes", fetch)
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        url = f"/api/sources/{policy.id}/objective-refresh"
        failed = client.post(url, headers=HEADERS, json={"confirmed": True})
        assert failed.status_code == 400
        assert "provider retrieval or response validation" in failed.json()["detail"]
        assert "private provider error" not in failed.text
        history = client.get(f"/api/sources/{policy.id}/objective-attempts").json()["attempts"]
        assert len(history) == 1 and history[0]["status"] == "failed"
        assert history[0]["inserted"] == 0
        assert client.post(url, headers=HEADERS, json={"confirmed": True}).status_code == 429
