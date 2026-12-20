# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Thin local workspace endpoints for source discovery and intake."""

from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI, Query
from pydantic import BaseModel, Field

from quant_platform.data.alternative_preview import Preview, preview
from quant_platform.data.catalog_intake import preview_indicator, refresh_source
from quant_platform.data.catalog_jobs import MAX_ENABLED, configure, enabled
from quant_platform.data.economic import ARCHIVE_LABEL, ARCHIVE_SERIES, ARCHIVE_URL, EconomicStore
from quant_platform.data.expanded_feeds import REVIEW_REQUIRED
from quant_platform.data.objective_sources import (
    attempt_id as objective_attempt_id,
)
from quant_platform.data.objective_sources import (
    configurations as objective_configurations,
)
from quant_platform.data.objective_sources import (
    configure as configure_objective,
)
from quant_platform.data.objective_sources import refresh_configured
from quant_platform.data.objective_sources import (
    supported as objective_supported,
)
from quant_platform.data.registry import Registry
from quant_platform.data.source_catalog import (
    DIRECTORIES,
    Catalog,
    Source,
    add_feed,
    discover,
    sec_contact_configured,
)
from quant_platform.data.source_permissions import capture_allowed, set_capture_permission
from quant_platform.data.source_routes import configure_route, routes
from quant_platform.domain.instruments import AssetClass, ListingId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.operations import Operations


class Confirmation(BaseModel):
    confirmed: Literal[True]


class ObjectiveSchedule(Confirmation):
    enabled: bool = Field(strict=True)


class SourceSchedule(Confirmation):
    ids: list[str] = Field(max_length=MAX_ENABLED)


class RouteRecord(Confirmation):
    listing_id: UUID | None
    local_model: bool = False


class FeedRecord(Confirmation):
    provider: str
    title: str
    url: str


class CapturePermission(Confirmation):
    note: str = Field(max_length=500)


class NumericPreview(Confirmation):
    archive: bool = False


class PublicPreview(Confirmation):
    provider: Preview
    topic: str
    actor: str = ""


SourceStatus = Literal["untried", "success", "failed", "pending"]


def source_status(status: str) -> SourceStatus:
    """Last recorded local attempt, not proof of ongoing provider access."""
    if status.startswith(("Success:", "Preview retrieved")):
        return "success"
    if status.startswith(("Failed", "Preview failed")):
        return "failed"
    if status == "Not acquired":
        return "untried"
    return "pending"


def _exact_issuer_ticker(source: Source, text: str) -> bool:
    """Rank literal seed/discovered ticker matches; never establish identity."""
    if source.kind != "sec" or not text:
        return False
    title = source.title.casefold()
    if title == text:
        return True
    _, delimiter, suffix = title.rpartition(" (")
    return bool(delimiter and suffix.endswith(")") and text in suffix[:-1].split(", "))


def register_catalog(app: FastAPI, data: Path) -> None:
    @app.get("/api/sources")
    def sources(
        provider: str = "",
        q: str = "",
        state: Literal["", "untried", "success", "failed", "pending", "scheduled", "facts"] = "",
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> dict[str, object]:
        catalog = Catalog(data / "sources.sqlite").all()
        path = data / "operations.sqlite"
        settings = Operations(path, read_only=True).settings() if path.is_file() else {}
        text = q.casefold().strip()
        scheduled = enabled(settings)
        routing = routes(settings)
        objectives = objective_configurations(settings)
        objective_ids = {key for key, config in objectives.items() if config.enabled}
        registry_path = data / "registry.sqlite"
        equities: dict[str, str] = (
            {
                str(item.listing.listing_id): str(item.listing.instrument_id)
                for item in Registry(registry_path, read_only=True).listings()
                if item.asset_class == AssetClass.EQUITY
            }
            if registry_path.is_file()
            else {}
        )

        def route_status(source: Source) -> str:
            if not objective_supported(source):
                return "unsupported"
            if source.kind != "sec":
                return "not_required"
            route = routing.get(source.id)
            listing = str(route[0]) if route and route[0] is not None else ""
            entity = equities.get(listing)
            prior = objectives.get(source.id)
            if prior is not None and (listing != prior.listing or entity != prior.entity):
                return "identity_changed"
            return "route_present" if entity is not None else "route_missing"

        statuses = {
            s.id: settings.get(f"public.catalog.source.{s.id}.status", "Not acquired")
            for s in catalog
        }
        states = {id_: source_status(status) for id_, status in statuses.items()}
        counts = {
            key: sum(value == key for value in states.values())
            for key in ("untried", "success", "failed", "pending")
        }
        rows = [
            s
            for s in catalog
            if (not provider or provider == s.provider)
            and (not text or text in f"{s.title} {s.url}".casefold())
            and (
                not state
                or (state == "scheduled" and s.id in scheduled)
                or (state == "facts" and s.id in objective_ids)
                or states[s.id] == state
            )
        ]
        if provider == "sec" and text:
            # Stable sort preserves the existing order within both groups.
            rows.sort(key=lambda source: not _exact_issuer_ticker(source, text))
        return {
            "total": len(catalog),
            "matched": len(rows),
            "offset": offset,
            "scheduled": scheduled,
            "objective_scheduled": len(objective_ids),
            "objective_runtime": {
                "backend_sec_contact_configured": sec_contact_configured(),
                "worker_heartbeat": settings.get("worker.heartbeat"),
                "worker_status": settings.get("objective.worker.status"),
            },
            "status_counts": counts,
            "directories": [
                {
                    "id": key,
                    "name": name,
                    "reference": url,
                    "count": sum(s.provider == key for s in catalog),
                    "status": settings.get(f"public.catalog.{key}.status", "Not discovered"),
                }
                for key, (url, name) in DIRECTORIES.items()
            ],
            "sources": [
                {
                    **asdict(s),
                    "route": (
                        str(routing[s.id][0]) if s.id in routing and routing[s.id][0] else None
                    ),
                    "local_model": routing[s.id][1] if s.id in routing else False,
                    "capture_allowed": capture_allowed(s, settings),
                    "review_required": s.provider in REVIEW_REQUIRED,
                    "archive_allowed": s.kind == "valet" and s.url == ARCHIVE_URL,
                    "objective_supported": objective_supported(s),
                    "objective_route_status": route_status(s),
                    "objective_configured": s.id in objectives,
                    "objective_listing": objectives[s.id].listing if s.id in objectives else None,
                    "exact_issuer_ticker": _exact_issuer_ticker(s, text),
                    "objective_enabled": s.id in objectives and objectives[s.id].enabled,
                    "objective_status": settings.get(
                        f"public.catalog.source.{objective_attempt_id(s)}.status",
                        "Not acquired",
                    ),
                    "objective_attempt": settings.get(
                        f"public.catalog.source.{objective_attempt_id(s)}.attempt",
                    ),
                    "status": statuses[s.id],
                    "attempt": settings.get(f"public.catalog.source.{s.id}.attempt"),
                }
                for s in rows[offset : offset + limit]
            ],
        }

    @app.get("/api/sources/{id_}/attempts")
    def source_attempts(id_: str) -> dict[str, object]:
        source = Catalog(data / "sources.sqlite").get(id_)
        path = data / "operations.sqlite"
        rows = Operations(path, read_only=True).catalog_attempts(id_) if path.is_file() else []
        return {"source": source.title, "attempts": [asdict(row) for row in rows]}

    @app.post("/api/sources/add-feed")
    def add(body: FeedRecord) -> dict[str, str]:
        return {"id": add_feed(data, body.provider, body.title, body.url)}

    @app.post("/api/sources/{id_}/capture-permission")
    def permission(id_: str, body: CapturePermission) -> dict[str, bool]:
        set_capture_permission(data, id_, body.note)
        return {"saved": True}

    @app.get("/api/sources/{id_}/objective-attempts")
    def objective_attempts(id_: str) -> dict[str, object]:
        source = Catalog(data / "sources.sqlite").get(id_)
        path = data / "operations.sqlite"
        rows = (
            Operations(path, read_only=True).catalog_attempts(objective_attempt_id(source))
            if path.is_file()
            else []
        )
        return {
            "source": source.title + " · objective facts",
            "attempts": [asdict(r) for r in rows],
        }

    @app.post("/api/sources/{id_}/objectives")
    def objective_schedule(id_: str, body: ObjectiveSchedule) -> dict[str, bool]:
        configure_objective(data, id_, body.enabled)
        return {"saved": True}

    @app.post("/api/sources/{id_}/objective-refresh")
    def objective_refresh(id_: str, body: Confirmation) -> dict[str, int]:
        return {"inserted": refresh_configured(data, id_)}

    @app.post("/api/sources/{id_}/route")
    def route(id_: str, body: RouteRecord) -> dict[str, bool]:
        configure_route(
            data, id_, ListingId(body.listing_id) if body.listing_id else None, body.local_model
        )
        return {"saved": True}

    @app.post("/api/sources/discover/{provider}")
    def discover_sources(provider: str, body: Confirmation) -> dict[str, int]:
        return {"discovered": discover(data, provider)}

    @app.post("/api/sources/schedule")
    def schedule_sources(body: SourceSchedule) -> dict[str, int]:
        configure(data, body.ids)
        return {"enabled": len(body.ids)}

    @app.post("/api/sources/{id_}/refresh")
    def acquire_source(id_: str, body: Confirmation) -> dict[str, int]:
        return refresh_source(data, id_)

    @app.post("/api/sources/{id_}/preview")
    def indicator_preview(id_: str, body: NumericPreview) -> dict[str, object]:
        return preview_indicator(data, id_, archive=body.archive)

    @app.get("/api/economic/policy-rate")
    def policy_history(as_of: datetime | None = None, history: bool = False) -> dict[str, object]:
        now = datetime.now(UTC)
        cutoff = utc_timestamp(as_of) if as_of is not None else now
        if cutoff > now:
            raise ValueError("Information cutoff cannot be in the future")
        path = data / "economic.sqlite"
        rows = (
            EconomicStore(path, read_only=True).read(
                ARCHIVE_SERIES,
                as_of=cutoff,
                history=history,
            )
            if path.is_file()
            else []
        )
        return {
            "source": ARCHIVE_LABEL,
            "url": ARCHIVE_URL,
            "as_of": cutoff.isoformat(),
            "history": history,
            "observations": [
                {
                    "period": row.period.isoformat(),
                    "available_at": row.available_at.isoformat(),
                    "value": str(row.value) if row.value is not None else None,
                }
                for row in rows
            ],
        }

    @app.post("/api/public-preview")
    def public_preview(body: PublicPreview) -> dict[str, object]:
        return preview(data, body.provider, body.topic, actor=body.actor)
