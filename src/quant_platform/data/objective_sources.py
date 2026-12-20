# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Opt-in free numeric outcomes, with explicit identity and actual knowledge time."""

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import cast
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from quant_platform.data.catalog_intake import parse_valet_observations
from quant_platform.data.company_facts import MAX_BYTES, parse_company_facts
from quant_platform.data.economic import (
    ARCHIVE_SERIES,
    ARCHIVE_URL,
    EconomicObservation,
    EconomicStore,
)
from quant_platform.data.registry import Registry
from quant_platform.data.source_catalog import Catalog, Source, fetch_bytes, sec_contact_configured
from quant_platform.data.source_routes import routes
from quant_platform.domain.instruments import AssetClass, ListingId
from quant_platform.information import Information, InformationStore
from quant_platform.objective_metrics import POLICY_METRIC
from quant_platform.operations import NotDue, Operations
from quant_platform.state_factors import Scope, StateKey
from quant_platform.state_journal import StateRecord, record_state

PREFIX = "objective.schedule."
MAX_ENABLED = 12
SEC_CONTACT_BLOCK = "Blocked: configure SEC_USER_AGENT in the requesting process"


@dataclass(frozen=True, slots=True)
class Configuration:
    enabled: bool
    listing: str | None
    entity: str


def configurations(settings: dict[str, str]) -> dict[str, Configuration]:
    result: dict[str, Configuration] = {}
    for key, value in settings.items():
        if not key.startswith(PREFIX):
            continue
        row: object = json.loads(value)
        if not isinstance(row, dict):
            raise ValueError("Invalid objective schedule")
        fields = cast(dict[str, object], row)
        active, listing, entity = fields.get("enabled"), fields.get("listing"), fields.get("entity")
        if type(active) is not bool or (listing is not None and not isinstance(listing, str)):
            raise ValueError("Invalid objective schedule")
        if not isinstance(entity, str) or not entity:
            raise ValueError("Invalid objective entity")
        result[key.removeprefix(PREFIX)] = Configuration(active, listing, entity)
    return result


def supported(source: Source) -> bool:
    policy = source.kind == "valet" and source.provider == "valet" and source.url == ARCHIVE_URL
    return policy or (
        source.kind == "sec"
        and source.provider == "sec"
        and bool(re.fullmatch(r"https://data\.sec\.gov/submissions/CIK\d{10}\.json", source.url))
    )


def attempt_id(source: Source) -> str:
    return "objective." + source.id


def identity(data: Path, source: Source, settings: dict[str, str]) -> Configuration:
    if not supported(source):
        raise ValueError("Select the reviewed policy rate or a SEC issuer")
    if source.kind == "valet":
        return Configuration(True, None, "canada")
    route = routes(settings).get(source.id)
    path = data / "registry.sqlite"
    if route and route[0] is not None and path.is_file():
        for item in Registry(path, read_only=True).listings():
            if item.listing.listing_id == route[0] and item.asset_class == AssetClass.EQUITY:
                return Configuration(True, str(route[0]), str(item.listing.instrument_id))
    raise ValueError("First route the SEC issuer to a verified registered equity")


def configure(data: Path, source_id: str, active: bool) -> None:
    source = Catalog(data / "sources.sqlite").get(source_id)
    if not supported(source):
        raise ValueError("Unsupported objective source")
    path = data / "operations.sqlite"
    Operations(path)
    # Serialize configuration changes across API requests and keep the verified
    # route, capacity check and immutable issuer association in one transaction.
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        settings = dict(
            cast(
                list[tuple[str, str]],
                conn.execute(
                    "SELECT key,value FROM settings",
                ).fetchall(),
            )
        )
        existing = configurations(settings)
        prior = existing.get(source_id)
        if not active:
            if prior is None:
                return
            current = Configuration(False, prior.listing, prior.entity)
        else:
            current = identity(data, source, settings)
            if prior is not None and (prior.listing, prior.entity) != (
                current.listing,
                current.entity,
            ):
                raise ValueError("Objective mapping is immutable; review registry identity offline")
            if current.listing and any(
                key != source_id and config.entity == current.entity and config.listing is not None
                for key, config in existing.items()
            ):
                raise ValueError("Company already has a configured SEC issuer")
            active_count = sum(x.enabled for x in existing.values())
            if not (prior and prior.enabled) and active_count >= MAX_ENABLED:
                raise ValueError("Pause an objective source before enabling another (maximum 12)")
        conn.execute(
            "INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (PREFIX + source_id, json.dumps(asdict(current))),
        )


@dataclass(frozen=True, slots=True)
class Measurement:
    scope: Scope
    entity: str
    factor: str
    metric: str
    unit: str
    start: date
    end: date
    value: Decimal
    source: str
    group: str
    cluster: str
    title: str
    url: str


def capture_measurement(
    path: Path,
    row: Measurement,
    received: datetime,
    listing: ListingId | None,
) -> int:
    """Append changed normalized facts with lineage; unchanged polls are idempotent.

    The last version ID participates in the new ID, preserving A→B→A revisions.
    Evidence can survive an interrupted write; a retry completes the same record.
    """
    store = InformationStore(path)
    target = json.dumps(
        asdict(
            StateKey(
                row.scope,
                row.entity,
                row.factor,
                row.metric,
                row.start,
                row.end,
                row.unit,
            )
        ),
        sort_keys=True,
        default=str,
    )
    with closing(sqlite3.connect(path)) as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='state_records'").fetchone()
        prior = (
            cast(
                tuple[str, str] | None,
                conn.execute(
                    "SELECT id,payload FROM state_records WHERE kind='objective' "
                    "AND target=? AND json_extract(payload,'$.source')=? "
                    "ORDER BY known DESC,id DESC LIMIT 1",
                    (target, row.source),
                ).fetchone(),
            )
            if exists
            else None
        )
    if prior is not None and StateRecord.model_validate_json(prior[1]).quote == row.title:
        return 0
    key = json.dumps(asdict(row), default=str, sort_keys=True)
    evidence = uuid5(NAMESPACE_URL, f"objective:{key}:{prior[0] if prior else ''}")
    listings = (listing,) if listing is not None else ()
    store.append(
        [
            Information(
                evidence, row.source, row.title, row.url, "", None, received, listings, "routine"
            )
        ]
    )
    normalized = StateRecord(
        id=uuid5(NAMESPACE_URL, f"objective-record:{evidence}"),
        scope=row.scope,
        entity=row.entity,
        factor=row.factor,
        metric=row.metric,
        unit=row.unit,
        period_start=row.start,
        period_end=row.end,
        kind="objective",
        source=row.source,
        group=row.group,
        evidence_cluster=row.cluster,
        evidence=evidence,
        quote=row.title,
        value=float(row.value),
        confirmed=True,
    )
    return record_state(path, normalized, listings)


def refresh(data: Path, source: Source, config: Configuration, ops: Operations) -> int:
    settings = ops.settings()
    if (
        not config.enabled
        or configurations(settings).get(source.id) != config
        or identity(data, source, settings) != config
    ):
        raise ValueError("Objective source is not enabled or its identity changed")
    host = "sec" if source.kind == "sec" else "boc"
    if host == "sec" and not sec_contact_configured():
        raise ValueError(SEC_CONTACT_BLOCK)
    interval = timedelta(days=1 if host == "boc" else 3)
    started = ops.claim_catalog(attempt_id(source), host, interval)
    count = 0
    measurements: list[Measurement] = []
    versions: list[EconomicObservation] = []
    phase = "provider retrieval or response validation"
    try:
        if host == "sec":
            cik = int(source.url.rsplit("CIK", 1)[1].removesuffix(".json"))
            url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
            raw = fetch_bytes(url, max_bytes=MAX_BYTES)
            received = datetime.now(UTC)
            facts = parse_company_facts(raw, cik, received.date())
            for fact in facts:
                accession = fact.accession
                link = (
                    f"https://www.sec.gov/Archives/edgar/data/{cik}/"
                    f"{accession.replace('-', '')}/{accession}-index.htm"
                )
                title = (
                    f"SEC Company Facts {fact.concept}: {fact.value} {fact.currency}; "
                    f"{fact.start} to {fact.end - timedelta(days=1)} inclusive; "
                    f"{fact.form} filed {fact.filed}; accession {accession}"
                )
                measurements.append(
                    Measurement(
                        "company",
                        config.entity,
                        fact.factor,
                        fact.metric,
                        fact.currency.lower() + "_millions",
                        fact.start,
                        fact.end,
                        fact.value / Decimal(1_000_000),
                        f"sec:companyfacts:{cik}",
                        f"issuer:cik:{cik}",
                        f"sec:accession:{accession}",
                        title,
                        link,
                    )
                )
        else:
            url = f"https://www.bankofcanada.ca/valet/observations/{ARCHIVE_SERIES}/json?recent=10"
            raw = fetch_bytes(url)
            received = datetime.now(UTC)
            rows = parse_valet_observations(raw, ARCHIVE_SERIES)
            for row in rows:
                day = date.fromisoformat(str(row["year"]))
                value = Decimal(str(row["value"])) if row["value"] is not None else None
                versions.append(EconomicObservation(ARCHIVE_SERIES, day, received, value))
                completed = received.astimezone(ZoneInfo("America/Toronto")).date()
                if value is not None and day < completed:
                    measurements.append(
                        Measurement(
                            "global",
                            "canada",
                            "monetary_conditions",
                            POLICY_METRIC,
                            "percent",
                            day,
                            day + timedelta(days=1),
                            value,
                            "bank-of-canada:valet:v39079",
                            "bank-of-canada",
                            f"boc:v39079:{day}",
                            f"Bank of Canada V39079: {value}% on {day}",
                            ARCHIVE_URL,
                        )
                    )
        if not measurements:
            phase = "no supported completed observations"
            raise ValueError("No supported completed objective observations returned")
        phase = "configuration recheck"
        current = ops.settings()
        if (
            configurations(current).get(source.id) != config
            or identity(data, source, current) != config
        ):
            raise ValueError("Objective configuration changed during acquisition")
        phase = "local storage or normalization"
        if host == "boc":
            EconomicStore(data / "economic.sqlite").append(versions)
        listing = ListingId(UUID(config.listing)) if config.listing else None
        for measurement in measurements:
            count += capture_measurement(
                data / "information.sqlite",
                measurement,
                received,
                listing,
            )
    except (ValueError, OSError, sqlite3.Error, DecimalException):
        summary = f"Failed objective acquisition: {phase}; {count} records committed before error"
        ops.finish_catalog(
            attempt_id(source),
            started,
            "failed",
            summary,
            inserted=count,
        )
        raise ValueError(summary) from None
    ops.finish_catalog(
        attempt_id(source),
        started,
        "success",
        f"Success: {count} new objective records",
        received=len(measurements),
        inserted=count,
    )
    return count


def refresh_configured(data: Path, source_id: str) -> int:
    """Explicit request for an already-enabled source; same checks as the worker."""
    source = Catalog(data / "sources.sqlite").get(source_id)
    path = data / "operations.sqlite"
    settings = Operations(path, read_only=True).settings() if path.is_file() else {}
    config = configurations(settings).get(source_id)
    if config is None or not config.enabled:
        raise ValueError("Enable the verified objective schedule before requesting facts")
    return refresh(data, source, config, Operations(path))


def refresh_due(data: Path, ops: Operations) -> None:
    settings = ops.settings()
    configured = configurations(settings)
    if not any(x.enabled for x in configured.values()):
        return
    catalog = Catalog(data / "sources.sqlite")
    for source_id, config in sorted(
        configured.items(),
        key=lambda pair: settings.get(f"public.catalog.source.objective.{pair[0]}.attempt", ""),
    ):
        if not config.enabled:
            continue
        try:
            source = catalog.get(source_id)
            if identity(data, source, ops.settings()) != config:
                raise ValueError("Objective identity changed")
        except ValueError:
            key = f"public.catalog.source.objective.{source_id}.status"
            warning = "Blocked: confirmed objective mapping or route changed"
            if settings.get(key) != warning:
                ops.set_setting(key, warning)
            continue
        if source.kind == "sec" and not sec_contact_configured():
            key = f"public.catalog.source.{attempt_id(source)}.status"
            if settings.get(key) != SEC_CONTACT_BLOCK:
                ops.set_setting(key, SEC_CONTACT_BLOCK)
            continue  # Do not reserve a cooldown or starve unrelated providers.
        # Identity is checked again immediately before I/O and before writes.
        try:
            refresh(data, source, config, ops)
        except NotDue:
            continue
        except (ValueError, OSError, sqlite3.Error, DecimalException):
            pass
        break
