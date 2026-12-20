"""Local company assessment, forecast journal and worker configuration endpoints."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import FastAPI
from pydantic import BaseModel, Field

from quant_platform.company_factors import (
    Assessment,
    Confidence,
    Factor,
    assessments,
    record_assessment,
)
from quant_platform.company_features import financial_features
from quant_platform.data.company_aliases import aliases, configure_aliases
from quant_platform.data.registry import Registry
from quant_platform.domain.instruments import AssetClass, InstrumentId, ListingId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.factor_definitions import add_definition, definitions
from quant_platform.information import InformationStore
from quant_platform.local_intelligence import (
    MODEL_KEY,
    configure_model,
    suggestions,
    unlinked_suggestions,
)
from quant_platform.operations import Operations
from quant_platform.predictions import ForecastStore
from quant_platform.state_factors import RUBRIC_VERSION, state_rubric
from quant_platform.state_journal import (
    StateRecord,
    aggregate_accuracy,
    journal,
    record_state,
    reputation,
)
from quant_platform.state_journal import (
    aggregate as aggregate_state,
)


class ModelRecord(BaseModel):
    name: str
    confirmed: Literal[True]


class AliasRecord(BaseModel):
    names: list[str] = Field(max_length=15)
    confirmed: Literal[True]


class DefinitionRecord(BaseModel):
    key: str
    description: str
    confirmed: Literal[True]


class EventRecord(BaseModel):
    id: UUID
    category: str
    question: str
    due: datetime
    confirmed: Literal[True]


class ClaimRecord(BaseModel):
    id: UUID
    source: str
    probability: float = Field(ge=0, le=1, strict=True)
    evidence: UUID
    confirmed: Literal[True]


class OutcomeRecord(BaseModel):
    outcome: bool = Field(strict=True)
    evidence: UUID
    confirmed: Literal[True]


class FactorRecord(BaseModel):
    id: UUID
    previous_id: UUID | None = None
    factor: Factor
    score: int | None = Field(ge=-2, le=2, strict=True)
    confidence: Confidence | None
    rationale: str = Field(min_length=1, max_length=2000)
    evidence_ids: list[UUID] = Field(max_length=20)
    confirmed: Literal[True]


def register_companies(app: FastAPI, data: Path) -> None:
    path = data / "information.sqlite"
    registry_path = data / "registry.sqlite"

    def company(instrument: InstrumentId) -> tuple[ListingId, ...]:
        if registry_path.is_file():
            listings = tuple(
                item.listing.listing_id
                for item in Registry(registry_path, read_only=True).listings()
                if item.listing.instrument_id == instrument
                and item.asset_class == AssetClass.EQUITY
            )
            if listings:
                return listings
        raise ValueError("Choose a registered equity instrument")

    @app.get("/api/company-factors/model")
    def model_settings() -> dict[str, str]:
        op_path = data / "operations.sqlite"
        settings = Operations(op_path, read_only=True).settings() if op_path.is_file() else {}
        return {
            "name": settings.get(MODEL_KEY, ""),
            "status": settings.get("intelligence.status", "Not configured"),
            "forecast_status": settings.get("intelligence.forecasts.status", "Not started"),
        }

    @app.post("/api/company-factors/model")
    def save_model(body: ModelRecord) -> dict[str, bool]:
        configure_model(data, body.name)
        return {"saved": True}

    @app.post("/api/company-factors/definitions")
    def define(body: DefinitionRecord) -> dict[str, str]:
        add_definition(path, body.key, body.description)
        return {"key": body.key}

    def cutoff_at(as_of: datetime | None) -> datetime:
        now = datetime.now(UTC)
        cutoff = utc_timestamp(as_of) if as_of is not None else now
        if cutoff > now:
            raise ValueError("Information cutoff cannot be in the future")
        return cutoff

    @app.get("/api/company-factors/state-journal")
    def state_journal(
        as_of: datetime | None = None,
        offset: int = 0,
        kind: Literal["", "claim", "objective"] = "",
    ) -> dict[str, object]:
        cutoff = cutoff_at(as_of)
        return {
            **journal(path, cutoff, offset=offset, kind=kind),
            "as_of": cutoff.isoformat(),
            "rubric": state_rubric(definitions(path, cutoff)),
        }

    @app.get("/api/company-factors/state-reputation")
    def state_reputation(source: str, as_of: datetime | None = None) -> dict[str, object]:
        return reputation(path, source, cutoff_at(as_of))

    @app.get("/api/company-factors/state-accuracy")
    def state_accuracy(as_of: datetime | None = None, offset: int = 0) -> dict[str, object]:
        return aggregate_accuracy(path, cutoff_at(as_of), offset=offset)

    @app.get("/api/company-factors/state-journal/{record_id}/aggregate")
    def state_aggregate(record_id: UUID, as_of: datetime | None = None) -> dict[str, object]:
        return aggregate_state(path, record_id, cutoff_at(as_of))

    @app.post("/api/company-factors/state-journal")
    def save_state(body: StateRecord) -> dict[str, int]:
        listings: tuple[ListingId, ...] = ()
        if body.scope == "company":
            listings = company(InstrumentId(UUID(body.entity)))
        return {"inserted": record_state(path, body, listings)}

    @app.get("/api/company-factors/scoped-drafts")
    def scoped_drafts(as_of: datetime | None = None) -> dict[str, object]:
        cutoff = cutoff_at(as_of)
        return {
            "as_of": cutoff.isoformat(),
            "rubric_version": RUBRIC_VERSION,
            "rubric": state_rubric(definitions(path, cutoff)),
            "suggestions": unlinked_suggestions(path, cutoff),
        }

    @app.get("/api/companies/{instrument_id}/aliases")
    def company_aliases(instrument_id: UUID) -> dict[str, object]:
        instrument = InstrumentId(instrument_id)
        company(instrument)
        ops = data / "operations.sqlite"
        settings = Operations(ops, read_only=True).settings() if ops.is_file() else {}
        return {"names": aliases(settings).get(instrument, ())}

    @app.post("/api/companies/{instrument_id}/aliases")
    def save_aliases(instrument_id: UUID, body: AliasRecord) -> dict[str, bool]:
        configure_aliases(data, InstrumentId(instrument_id), body.names)
        return {"saved": True}

    @app.get("/api/companies/{instrument_id}/forecasts")
    def events(instrument_id: UUID, as_of: datetime | None = None) -> dict[str, object]:
        company(InstrumentId(instrument_id))
        cutoff = cutoff_at(as_of)
        store = ForecastStore(path, read_only=True)
        return {
            "events": store.events(instrument_id, cutoff),
            "evaluation": store.evaluate(instrument_id, cutoff),
        }

    @app.post("/api/companies/{instrument_id}/forecasts")
    def event(instrument_id: UUID, body: EventRecord) -> dict[str, int]:
        company(InstrumentId(instrument_id))
        if body.category not in definitions(path, datetime.now(UTC)) and (
            body.category != "price_direction"
        ):
            raise ValueError("Choose a defined factor or price_direction")
        return {
            "inserted": ForecastStore(path).create(
                body.id, instrument_id, body.category, body.question, body.due
            )
        }

    @app.post("/api/companies/{instrument_id}/forecasts/{event_id}/claims")
    def claim(instrument_id: UUID, event_id: UUID, body: ClaimRecord) -> dict[str, int]:
        listings = company(InstrumentId(instrument_id))
        return {
            "inserted": ForecastStore(path).claim(
                body.id,
                event_id,
                body.source,
                body.probability,
                body.evidence,
                instrument_id,
                listings,
            )
        }

    @app.post("/api/companies/{instrument_id}/forecasts/{event_id}/outcome")
    def outcome(instrument_id: UUID, event_id: UUID, body: OutcomeRecord) -> dict[str, int]:
        listings = company(InstrumentId(instrument_id))
        return {
            "inserted": ForecastStore(path).resolve(
                event_id, body.outcome, body.evidence, instrument_id, listings
            )
        }

    @app.get("/api/companies/{instrument_id}/forecasts/{event_id}/aggregate")
    def aggregate(
        instrument_id: UUID, event_id: UUID, as_of: datetime | None = None
    ) -> dict[str, object]:
        company(InstrumentId(instrument_id))
        if not path.is_file():
            raise ValueError("No forecast history")
        cutoff = cutoff_at(as_of)
        store = ForecastStore(path, read_only=True)
        result = store.aggregate(event_id, cutoff, instrument_id)
        return {**result, "snapshots": store.snapshots(event_id, cutoff)}

    @app.get("/api/companies/{instrument_id}/financial-features")
    def features(instrument_id: UUID, as_of: datetime | None = None) -> dict[str, object]:
        company(InstrumentId(instrument_id))
        return financial_features(path, str(instrument_id), cutoff_at(as_of))

    @app.get("/api/companies/{instrument_id}/factors")
    def factors(instrument_id: UUID, as_of: datetime | None = None) -> dict[str, object]:
        instrument = InstrumentId(instrument_id)
        listings = company(instrument)
        cutoff = cutoff_at(as_of)
        evidence: list[dict[str, object]] = []
        if path.is_file():
            evidence, _ = InformationStore(path, read_only=True).search(
                cutoff, listing_ids=listings, limit=50
            )
        return {
            "as_of": cutoff.isoformat(),
            "assessments": assessments(path, instrument, cutoff),
            "definitions": definitions(path, cutoff),
            "evidence": evidence,
            "suggestions": suggestions(path, listings, cutoff),
        }

    @app.post("/api/companies/{instrument_id}/factors")
    def save(instrument_id: UUID, body: FactorRecord) -> dict[str, int]:
        instrument = InstrumentId(instrument_id)
        listings = company(instrument)
        item = Assessment(
            body.id,
            body.previous_id,
            body.factor,
            body.score,
            body.confidence,
            body.rationale,
            tuple(body.evidence_ids),
        )
        return {"inserted": record_assessment(path, instrument, item, listings)}
