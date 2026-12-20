# free signals: https://194-242-56-10.sslip.io/m/gh
"""Loopback-only API for the next-generation graphical workspace."""

import csv
import hashlib
import json
import os
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Annotated, Literal, cast
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from quant_platform.artifacts import write_private
from quant_platform.backups import backup_local, backup_names
from quant_platform.catalog_api import register_catalog
from quant_platform.company_api import register_companies
from quant_platform.data.alpha_vantage import AlphaVantage
from quant_platform.data.bank_of_canada import SOURCE
from quant_platform.data.bars import BarStore
from quant_platform.data.fx import CAD, FxRate, FxStore, consolidate
from quant_platform.data.imports import ImportRejected, import_daily, provider_mappings
from quant_platform.data.massive import fetch_sessions
from quant_platform.data.portfolios import (
    MAX_MODELED_FILLS,
    CashClass,
    LedgerEntry,
    PaperReceipt,
    PortfolioStore,
    modeled_fill_id,
)
from quant_platform.data.quality import compare_closes
from quant_platform.data.registry import ReferenceListing, Registry
from quant_platform.data.statements import Statement, parse_statement
from quant_platform.data.valuation import stored_valuation
from quant_platform.domain.instruments import AssetClass, InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashDividend, CashMovement, Fill, StockSplit, replay
from quant_platform.domain.valuation import (
    exposure_percent,
    gross_exposure,
    position_values,
    price_shock,
)
from quant_platform.experiments import load_experiment, save_experiment
from quant_platform.information import EvidenceReview, Information, InformationStore, Priority
from quant_platform.ledger_performance import known_period, ledger_performance
from quant_platform.mean_reversion import Parameters, Result, run_mean_reversion
from quant_platform.mean_reversion_study import compare_windows
from quant_platform.operations import NotDue, Operations, QuotaExceeded
from quant_platform.portfolio_demo import portfolio_demo
from quant_platform.portfolio_simulation import portfolio_run_report, simulate_portfolio
from quant_platform.public_sources import PublicSource, refresh_public, source_status
from quant_platform.reconciliation import MAX_BALANCE_CSV_CHARS, reconciliation_report
from quant_platform.rehearsal import Rehearsal, rehearse
from quant_platform.research import PriceHistory, price_history
from quant_platform.risk import RiskAssessment, RiskLimits
from quant_platform.simulation_demo import demo_simulation
from quant_platform.strategies import threshold_targets
from quant_platform.sweep_api import register_sweep
from quant_platform.worker import WATCHLIST_KEY

Ledger = Literal["manual", "simulated"]
_ORIGINS = {"http://127.0.0.1:5173", "http://localhost:5173"}


class Registration(BaseModel):
    listing_id: UUID
    instrument_id: UUID
    symbol: str = Field(min_length=1, max_length=32)
    venue: str
    currency: str
    asset_class: AssetClass
    confirmed: Literal[True]


class Membership(BaseModel):
    name: str
    listing_id: UUID
    included: bool
    confirmed: Literal[True]


class Confirmed(BaseModel):
    confirmed: Literal[True]


class FxRecord(Confirmed):
    source: str = Field(min_length=1, max_length=73)
    currency: str
    rate: str = Field(max_length=80)
    at: datetime


class InformationRecord(Confirmed):
    id: UUID
    source: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=500)
    url: str = Field(default="", max_length=2000)
    notes: str = Field(default="", max_length=5000)
    published_at: datetime | None = None
    listings: list[UUID] = Field(max_length=100)
    priority: Priority = "routine"


class ReviewRecord(Confirmed):
    id: UUID
    previous_id: UUID | None = None
    listings: list[UUID] = Field(max_length=100)
    priority: Priority
    note: str = Field(default="", max_length=5000)


class ResearchRun(Confirmed):
    experiments: list[str] = Field(min_length=1, max_length=20)
    initial_cash: str = Field(max_length=80)
    quantity: str = Field(max_length=80)
    threshold: str = Field(max_length=80)
    fee: str = Field(max_length=80)
    slippage_bps: int = Field(ge=0, lt=10_000)
    max_wait_hours: int = Field(gt=0, le=8760)


class MeanReversionRun(Confirmed):
    symbol: Literal["SPY", "IVV", "VOO", "VTI", "ITOT", "SCHB"]
    start: date
    end: date
    windows: list[int] = Field(min_length=1, max_length=8)
    entry_z: float = Field(gt=0, le=5)
    max_hold: int = Field(ge=1, le=252)
    cost_bps: float = Field(ge=0, lt=1000)
    hurdle: float = Field(ge=0, le=1)
    min_samples: int = Field(default=10, ge=1, le=1000)
    split: date | None = None


class PublicSchedule(Confirmed):
    source: PublicSource
    enabled: bool


class Schedule(Confirmed):
    watchlist: str = Field(max_length=80)


class CreateBook(Confirmed):
    name: str = Field(min_length=1, max_length=80)


class CashRecord(Confirmed):
    entry_id: UUID
    effective_at: datetime
    currency: str
    amount: str = Field(max_length=80)


class FillRecord(Confirmed):
    entry_id: UUID
    effective_at: datetime
    listing_id: UUID
    quantity: str = Field(max_length=80)
    price: str = Field(max_length=80)
    fee: str = Field(default="0", max_length=80)


class ProposedChange(BaseModel):
    listing_id: UUID
    quantity: str = Field(max_length=80)


class RehearsalRequest(BaseModel):
    dataset: str = Field(min_length=1, max_length=150)
    currency: str
    changes: list[ProposedChange] = Field(min_length=1, max_length=MAX_MODELED_FILLS)
    fee: str = Field(max_length=80)
    slippage_bps: int = Field(ge=0, lt=10_000)
    max_age_hours: int = Field(ge=0, le=8760)
    max_position_bps: int = Field(ge=0, le=10_000)
    min_cash_bps: int = Field(ge=0, le=10_000)


class PaperCommit(Confirmed):
    id: UUID
    request: RehearsalRequest
    fingerprint: str = Field(min_length=64, max_length=64)
    rationale: str = Field(min_length=1, max_length=2000)


def fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


class CashClassifications(Confirmed):
    as_of: datetime
    classifications: dict[UUID, CashClass] = Field(min_length=1, max_length=5000)


class PerformancePreview(BaseModel):
    start: datetime
    end: datetime
    currency: str
    dataset: str = Field(min_length=1, max_length=150)
    max_age_hours: int = Field(ge=0, le=8760)
    external_ids: list[UUID] = Field(max_length=5000)
    internal_ids: list[UUID] = Field(max_length=5000)
    as_of: datetime | None = None


class StatementPreview(BaseModel):
    source: str = Field(min_length=1, max_length=100)
    content: str = Field(min_length=1, max_length=200_000)


class ReconciliationPreview(Confirmed):
    statement_at: datetime
    as_of: datetime | None = None
    content: str = Field(min_length=1, max_length=MAX_BALANCE_CSV_CHARS)


class StatementImport(StatementPreview):
    fingerprint: str = Field(min_length=64, max_length=64)
    confirmed: Literal[True]


class Download(Confirmed):
    provider: Literal["alpha-vantage"]
    listing_id: UUID
    symbol: str = Field(min_length=1, max_length=80)


class Freeze(Confirmed):
    dataset: str
    listing_id: UUID
    start: datetime
    end: datetime
    as_of: datetime
    fingerprint: str


def _fx_payload(rate: FxRate) -> dict[str, str]:
    return {
        "source": rate.source,
        "currency": rate.currency.code,
        "rate": str(rate.rate),
        "at": rate.at.isoformat(),
        "available_at": rate.available_at.isoformat(),
    }


def _history_payload(history: PriceHistory) -> dict[str, object]:
    payload: dict[str, object] = {
        "dataset": history.dataset,
        "listing_id": str(history.listing_id),
        "start": history.start.isoformat(),
        "end": history.end.isoformat(),
        "as_of": history.as_of.isoformat(),
        "bars": [
            {
                "start": bar.start.isoformat(),
                "end": bar.end.isoformat(),
                "available_at": bar.available_at.isoformat(),
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
            }
            for bar in history.bars
        ],
    }
    payload["fingerprint"] = hashlib.sha256(
        json.dumps(payload, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
    return payload


def _cutoff(value: datetime | None) -> datetime:
    now = datetime.now(UTC)
    result = utc_timestamp(value) if value is not None else now
    if result > now:
        raise ValueError("Information cutoff cannot be in the future")
    return result


def _reference(record: ReferenceListing) -> dict[str, str]:
    item = record.listing
    return {
        "listing_id": str(item.listing_id),
        "instrument_id": str(item.instrument_id),
        "symbol": item.symbol,
        "venue": item.venue_mic,
        "currency": item.currency.code,
        "asset_class": record.asset_class.value,
    }


def create_app(
    data_dir: Path = Path("data"),
    artifacts_dir: Path = Path("artifacts"),
    *,
    frontend_dist: Path | None = None,
) -> FastAPI:
    app = FastAPI(title="Quant Platform", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
    register_catalog(app, data_dir)
    register_companies(app, data_dir)
    register_sweep(app)
    registry_path = data_dir / "registry.sqlite"
    market_path = data_dir / "market.sqlite"
    fx_path = data_dir / "fx.sqlite"

    # Vite proxies /api from the same browser origin. Do not enable CORS or accept
    # cross-site writes; this is local protection, not remote authentication.
    @app.middleware("http")
    async def protect(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        origin = request.headers.get("origin")
        if origin is not None and origin not in _ORIGINS:
            return JSONResponse({"detail": "Untrusted origin"}, status_code=403)
        if request.method not in {"GET", "HEAD", "OPTIONS"} and (
            origin not in _ORIGINS or request.headers.get("x-quant-workspace") != "1"
        ):
            return JSONResponse(
                {"detail": "Local workspace confirmation required"}, status_code=403
            )
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ValueError)
    @app.exception_handler(DecimalException)
    async def invalid(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(NotDue)
    async def cooldown(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=429)

    @app.exception_handler(sqlite3.Error)
    async def storage_error(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": "Local database operation failed"}, status_code=409)

    def market() -> BarStore | None:
        return BarStore(market_path, read_only=True) if market_path.is_file() else None

    @app.get("/api/overview")
    def overview() -> dict[str, object]:
        now = datetime.now(UTC)
        books: list[dict[str, str]] = []
        for ledger in ("manual", "simulated"):
            path = data_dir / f"{ledger}-portfolios.sqlite"
            if path.is_file():
                books.extend(
                    {"id": str(book.portfolio_id), "name": book.name, "ledger": ledger}
                    for book in PortfolioStore(path, read_only=True).portfolios()
                )
        store = market()
        return {
            "as_of": now.isoformat(),
            "portfolios": books,
            "series_count": len(store.catalog(as_of=now)) if store else 0,
        }

    @app.get("/api/portfolio/{ledger}/{portfolio_id}")
    def portfolio(
        ledger: Ledger,
        portfolio_id: UUID,
        as_of: datetime | None = None,
        dataset: str | None = None,
        max_age_hours: int | None = None,
        fx_source: str | None = None,
        fx_max_age_hours: int | None = None,
        shock_bps: Annotated[int | None, Query(ge=-10_000, le=100_000)] = None,
    ) -> dict[str, object]:
        cutoff = _cutoff(as_of)
        if shock_bps is not None and dataset is None:
            raise ValueError("A price shock requires an explicit valuation dataset")
        path = data_dir / f"{ledger}-portfolios.sqlite"
        if not path.is_file():
            raise HTTPException(404, "Ledger does not exist")
        store = PortfolioStore(path, read_only=True)
        snap = store.snapshot(portfolio_id, as_of=cutoff)
        result: dict[str, object] = {
            "as_of": cutoff.isoformat(),
            "cash": {currency.code: str(money.amount) for currency, money in snap.cash.items()},
            "positions": [
                {
                    "listing_id": str(id_),
                    "symbol": listing.symbol,
                    "venue": listing.venue_mic,
                    "currency": listing.currency.code,
                    "quantity": str(snap.positions[id_]),
                    "instrument_id": str(listing.instrument_id),
                }
                for id_, listing in snap.listings.items()
            ],
            "valuation": None,
        }
        if dataset is not None:
            if max_age_hours is None or not 0 <= max_age_hours <= 8760:
                raise ValueError("Select an explicit maximum price age (0–8760 hours)")
            totals, marks = stored_valuation(
                snap,
                market(),
                dataset=dataset,
                as_of=cutoff,
                max_age=timedelta(hours=max_age_hours),
            )
            positions = position_values(
                snap, marks, as_of=cutoff, max_age=timedelta(hours=max_age_hours)
            )
            gross = gross_exposure(positions)
            exposures: list[dict[str, str | None]] = []
            for id_, marked in positions.items():
                share = exposure_percent(marked, gross[marked.currency])
                exposures.append(
                    {
                        "listing_id": str(id_),
                        "currency": marked.currency.code,
                        "value": str(marked.amount),
                        "gross_percent": str(share) if share is not None else None,
                    }
                )
            result["valuation"] = {
                "dataset": dataset,
                "totals": {currency.code: str(money.amount) for currency, money in totals.items()},
                "gross_exposure": {c.code: str(m.amount) for c, m in gross.items()},
                "exposures": exposures,
                "marks": [
                    {
                        "listing_id": str(id_),
                        "close": mark.close,
                        "end": mark.end.isoformat(),
                        "available_at": mark.available_at.isoformat(),
                    }
                    for id_, mark in marks.items()
                ],
            }
            if shock_bps is not None:
                stressed = price_shock(totals, positions.values(), shock_bps)
                result["stress"] = {
                    "shock_bps": shock_bps,
                    "totals": {c.code: str(m.amount) for c, m in stressed.items()},
                    "changes": {c.code: str((m - totals[c]).amount) for c, m in stressed.items()},
                }
            if fx_source is not None:
                try:
                    result["cad_valuation"] = cad_value(
                        totals,
                        fx_source,
                        fx_max_age_hours,
                        cutoff,
                        {str(id_): marked for id_, marked in positions.items()},
                        shock_bps=shock_bps,
                    )
                except ValueError as exc:
                    result["fx_error"] = str(exc)
        return result

    def cad_value(
        totals: dict[Currency, Money],
        source: str,
        max_age: int | None,
        cutoff: datetime,
        holdings: dict[str, Money],
        *,
        shock_bps: int | None = None,
    ) -> dict[str, object]:
        if max_age is None or not 0 <= max_age <= 8760:
            raise ValueError("Select an explicit maximum FX age (0–8760 hours)")
        rates = FxStore(fx_path, read_only=True).rates(source, cutoff) if fx_path.is_file() else []
        age = timedelta(hours=max_age)
        total, used = consolidate(totals, rates, source=source, as_of=cutoff, max_age=age)
        applied = {r.currency: r for r in used}
        gross = Money(Decimal(0), CAD)
        converted: dict[str, Money] = {}
        for key, value in holdings.items():
            marked, used = consolidate(
                {value.currency: value}, rates, source=source, as_of=cutoff, max_age=age
            )
            applied.update((r.currency, r) for r in used)
            converted[key] = marked
            gross += Money(marked.amount.copy_abs(), CAD)
        result: dict[str, object] = {
            "total": str(total.amount),
            "source": source,
            "gross_holdings": str(gross.amount),
            "rates": [_fx_payload(rate) for rate in applied.values()],
            "holdings": [
                {
                    "key": key,
                    "value": str(marked.amount),
                    "gross_percent": str(share)
                    if (share := exposure_percent(marked, gross)) is not None
                    else None,
                }
                for key, marked in converted.items()
            ],
        }
        if shock_bps is not None:
            stressed = price_shock({CAD: total}, converted.values(), shock_bps)[CAD]
            result["stress"] = {
                "shock_bps": shock_bps,
                "total": str(stressed.amount),
                "change": str((stressed - total).amount),
            }
        return result

    @app.get("/api/fx")
    def fx(source: str | None = None, as_of: datetime | None = None) -> dict[str, object]:
        cutoff = _cutoff(as_of)
        store = FxStore(fx_path, read_only=True) if fx_path.is_file() else None
        return {
            "sources": store.sources() if store else [],
            "as_of": cutoff.isoformat(),
            "rates": [_fx_payload(r) for r in store.rates(source, cutoff)]
            if source is not None and store is not None
            else [],
        }

    @app.post("/api/fx")
    def record_fx(body: FxRecord) -> dict[str, str]:
        # Manual entries cannot impersonate the verified adapter namespace.
        if not body.source.strip():
            raise ValueError("Choose a named manual FX source")
        source = "manual:" + body.source.strip()
        rate = FxRate(
            source, Currency(body.currency), Decimal(body.rate), _cutoff(body.at), datetime.now(UTC)
        )
        FxStore(fx_path).record(rate)
        return _fx_payload(rate)

    @app.post("/api/fx/bank-of-canada")
    def download_fx(_: Confirmed) -> dict[str, object]:
        # Deliberate user action only; no polling or automatic provider spend.
        try:
            return {"inserted": refresh_public(data_dir, "boc-fx"), "source": SOURCE}
        except OSError:
            raise HTTPException(409, "FX archive or storage failed") from None

    @app.get("/api/portfolio-summary/{ledger}")
    def portfolio_summary(
        ledger: Ledger,
        books: str,
        dataset: str,
        max_age_hours: int,
        fx_source: str,
        fx_max_age_hours: int,
        as_of: datetime | None = None,
    ) -> dict[str, object]:
        cutoff = _cutoff(as_of)
        ids = [UUID(id_) for id_ in books.split(",")]
        if not 1 <= len(ids) <= 100 or len(set(ids)) != len(ids):
            raise ValueError("Select distinct portfolios from one ledger")
        if not 0 <= max_age_hours <= 8760:
            raise ValueError("Select an explicit maximum price age")
        store = ledger_store(ledger, read_only=True)
        names = {book.portfolio_id: book.name for book in store.portfolios()}
        native: dict[Currency, Money] = {}
        rows: list[dict[str, object]] = []
        holdings: dict[str, Money] = {}
        labels: dict[str, str] = {}
        for id_ in ids:
            if id_ not in names:
                raise ValueError("Unknown portfolio in selected ledger")
            snapshot = store.snapshot(id_, as_of=cutoff)
            age = timedelta(hours=max_age_hours)
            totals, marks = stored_valuation(
                snapshot, market(), dataset=dataset, as_of=cutoff, max_age=age
            )
            for currency, amount in totals.items():
                native[currency] = native.get(currency, Money(Decimal(0), currency)) + amount
            for listing_id, marked in position_values(
                snapshot, marks, as_of=cutoff, max_age=age
            ).items():
                key = f"{id_}/{listing_id}"
                holdings[key] = marked
                labels[key] = f"{names[id_]} · {snapshot.listings[listing_id].symbol}"
            rows.append(
                {
                    "id": str(id_),
                    "name": names[id_],
                    "native": {c.code: str(m.amount) for c, m in totals.items()},
                }
            )
        result: dict[str, object] = {
            "as_of": cutoff.isoformat(),
            "ledger": ledger,
            "dataset": dataset,
            "books": rows,
            "native": {c.code: str(m.amount) for c, m in native.items()},
            "labels": labels,
        }
        try:
            result["cad_valuation"] = cad_value(
                native, fx_source, fx_max_age_hours, cutoff, holdings
            )
        except ValueError as exc:
            result["fx_error"] = str(exc)
        return result

    @app.get("/api/information")
    def information(
        as_of: datetime | None = None,
        q: Annotated[str, Query(max_length=500)] = "",
        priority: Priority | None = None,
        relevance: Literal["all", "unlinked", "manual", "simulated", "watchlist"] = "all",
        watchlist: str = "",
        reviewed: bool | None = None,
        offset: Annotated[int, Query(ge=0, le=10_000_000)] = 0,
        limit: Annotated[int, Query(ge=1, le=200)] = 200,
    ) -> dict[str, object]:
        cutoff = _cutoff(as_of)
        path = data_dir / "information.sqlite"

        def held_at_cutoff() -> dict[str, list[dict[str, str]]]:
            held: dict[str, list[dict[str, str]]] = {}
            for ledger in ("manual", "simulated"):
                book_path = data_dir / f"{ledger}-portfolios.sqlite"
                if not book_path.is_file():
                    continue
                store = PortfolioStore(book_path, read_only=True)
                for book in store.portfolios():
                    for id_ in store.snapshot(book.portfolio_id, as_of=cutoff).positions:
                        held.setdefault(str(id_), []).append({"name": book.name, "ledger": ledger})
            return held

        held: dict[str, list[dict[str, str]]] = {}
        selected: tuple[ListingId, ...] | None = None
        # Watchlist membership is current metadata, not historical membership.
        if relevance == "watchlist":
            lists = (
                Registry(registry_path, read_only=True).watchlists()
                if registry_path.is_file()
                else {}
            )
            selected = tuple(lists[watchlist]) if watchlist in lists else ()
        if relevance in ("manual", "simulated"):
            held = held_at_cutoff() if path.is_file() else {}
            selected = tuple(
                ListingId(UUID(id_))
                for id_, books in held.items()
                if any(book["ledger"] == relevance for book in books)
            )
        items: list[dict[str, object]] = []
        has_more = False
        if path.is_file():
            items, has_more = InformationStore(path, read_only=True).search(
                cutoff,
                query=q,
                priority=priority,
                listing_ids=selected,
                unlinked=relevance == "unlinked",
                reviewed=reviewed,
                offset=offset,
                limit=limit,
            )
        linked = {id_ for item in items for id_ in cast(list[str], item["listings"])}
        if linked and relevance not in ("manual", "simulated"):
            held = held_at_cutoff()
        return {
            "as_of": cutoff.isoformat(),
            "items": items,
            "offset": offset,
            "has_more": has_more,
            "held": {id_: held[id_] for id_ in linked if id_ in held},
        }

    @app.post("/api/information")
    def record_information(body: InformationRecord) -> dict[str, int]:
        for id_ in body.listings:
            registered_listing(id_)
        if not body.source.strip():
            raise ValueError("Name the information source")
        item = Information(
            body.id,
            "manual:" + body.source.strip(),
            body.title,
            body.url,
            body.notes,
            body.published_at,
            datetime.now(UTC),
            tuple(ListingId(id_) for id_ in body.listings),
            body.priority,
        )
        return {"inserted": InformationStore(data_dir / "information.sqlite").append([item])}

    @app.post("/api/information/{information_id}/review")
    def review_information(information_id: UUID, body: ReviewRecord) -> dict[str, int]:
        for id_ in body.listings:
            registered_listing(id_)
        path = data_dir / "information.sqlite"
        if not path.is_file():
            raise HTTPException(404, "Information store does not exist")
        review = EvidenceReview(
            body.id,
            information_id,
            body.previous_id,
            tuple(ListingId(id_) for id_ in body.listings),
            body.priority,
            body.note,
        )
        return {"inserted": InformationStore(path).review(review)}

    @app.post("/api/information/bank-of-canada")
    def download_press(_: Confirmed) -> dict[str, int]:
        return {"inserted": refresh_public(data_dir, "boc-press")}

    @app.get("/api/market")
    def catalog(as_of: datetime | None = None) -> list[dict[str, object]]:
        cutoff = _cutoff(as_of)
        store = market()
        if store is None:
            return []
        mappings: dict[str, dict[ListingId, str]] = {}
        result: list[dict[str, object]] = []
        for dataset, mark, observed in store.catalog_marks(as_of=cutoff):
            id_ = mark.listing_id
            source = dataset.split(":", 1)[0]
            if source not in mappings:
                try:
                    mappings[source] = provider_mappings(data_dir, source)
                except ValueError:
                    mappings[source] = {}
            result.append(
                {
                    "dataset": dataset,
                    "listing_id": str(id_),
                    "provider_symbol": mappings[source].get(id_),
                    "observed_at": observed.isoformat(),
                    "close": mark.close,
                    "end": mark.end.isoformat(),
                }
            )
        return result

    def read_history(
        dataset: str,
        listing_id: UUID,
        start: datetime,
        end: datetime,
        as_of: datetime | None,
    ) -> PriceHistory:
        cutoff = _cutoff(as_of)
        store = market()
        if store is None:
            raise HTTPException(404, "Market database does not exist")
        if utc_timestamp(end) - utc_timestamp(start) > timedelta(days=3660):
            raise ValueError("Select at most ten years per request")
        result = price_history(
            store, dataset, ListingId(listing_id), start=start, end=end, as_of=cutoff
        )
        if len(result.bars) > 20_000:
            raise ValueError("Select a smaller interval")
        return result

    @app.get("/api/history")
    def history(
        dataset: str,
        listing_id: UUID,
        start: datetime,
        end: datetime,
        as_of: datetime | None = None,
    ) -> dict[str, object]:
        return _history_payload(read_history(dataset, listing_id, start, end, as_of))

    @app.get("/api/market/compare")
    def compare_market(
        reference: str,
        candidate: str,
        listing_id: UUID,
        start: datetime,
        end: datetime,
        threshold_bps: int = 10,
        as_of: datetime | None = None,
    ) -> dict[str, object]:
        cutoff = _cutoff(as_of)
        if not 0 <= threshold_bps <= 10000:
            raise ValueError("Choose a discrepancy threshold between 0 and 10000 basis points")
        left = read_history(reference, listing_id, start, end, cutoff)
        right = read_history(candidate, listing_id, start, end, cutoff)
        rows: list[dict[str, object]] = []
        for item in compare_closes(left, right):
            bar = item.reference or item.candidate
            assert bar is not None
            difference = item.difference_bps
            rows.append(
                {
                    "start": bar.start.isoformat(),
                    "end": bar.end.isoformat(),
                    "reference_close": item.reference.close if item.reference else None,
                    "candidate_close": item.candidate.close if item.candidate else None,
                    "reference_known_at": (
                        item.reference.available_at.isoformat() if item.reference else None
                    ),
                    "candidate_known_at": (
                        item.candidate.available_at.isoformat() if item.candidate else None
                    ),
                    "difference_bps": str(difference) if difference is not None else None,
                    "flagged": difference is not None and difference.copy_abs() > threshold_bps,
                }
            )
        return {"as_of": cutoff.isoformat(), "rows": rows}

    def ledger_store(ledger: Ledger, *, read_only: bool = False) -> PortfolioStore:
        path = data_dir / f"{ledger}-portfolios.sqlite"
        if read_only and not path.is_file():
            raise HTTPException(404, "Ledger does not exist")
        return PortfolioStore(path, read_only=read_only)

    def registered_listing(listing_id: UUID) -> Listing:
        if registry_path.is_file():
            for item in Registry(registry_path, read_only=True).listings():
                if item.listing.listing_id == listing_id:
                    return item.listing
        raise ValueError("Register or adopt this listing first")

    @app.get("/api/portfolio/{ledger}/{portfolio_id}/performance-flows")
    def performance_flows(
        ledger: Ledger,
        portfolio_id: UUID,
        start: datetime,
        end: datetime,
    ) -> dict[str, object]:
        cutoff = datetime.now(UTC)
        store = ledger_store(ledger, read_only=True)
        records, classes = store.entries_with_cash_classes(portfolio_id, as_of=cutoff)
        _, period = known_period(records, start, end, cutoff)
        rows = [
            {
                "id": str(record.entry.entry_id),
                "effective_at": record.effective_at.isoformat(),
                "currency": record.entry.amount.currency.code,
                "amount": str(record.entry.amount.amount),
                "classification": classes.get(record.entry.entry_id, ""),
            }
            for record in period
            if isinstance(record.entry, CashMovement)
        ]
        if len(rows) > 5000:
            raise ValueError("Use a shorter performance period (maximum 5000 cash movements)")
        return {"as_of": cutoff.isoformat(), "rows": rows}

    @app.post("/api/portfolio/{ledger}/{portfolio_id}/cash-classifications")
    def classify_cash(
        ledger: Ledger,
        portfolio_id: UUID,
        body: CashClassifications,
    ) -> dict[str, int]:
        # Validate existing book without creating a new ledger on a rejected request.
        ledger_store(ledger, read_only=True)
        return {
            "inserted": ledger_store(ledger).classify_cash(
                portfolio_id,
                body.classifications,
                as_of=_cutoff(body.as_of),
            )
        }

    @app.post("/api/portfolio/{ledger}/{portfolio_id}/performance-preview")
    def preview_performance(
        ledger: Ledger, portfolio_id: UUID, body: PerformancePreview
    ) -> dict[str, object]:
        cutoff = _cutoff(body.as_of)
        result = ledger_performance(
            ledger_store(ledger, read_only=True).entries(portfolio_id, as_of=cutoff),
            market(),
            currency=Currency(body.currency),
            dataset=body.dataset,
            start=body.start,
            end=body.end,
            as_of=cutoff,
            max_age=timedelta(hours=body.max_age_hours),
            external_ids=set(body.external_ids),
            internal_ids=set(body.internal_ids),
        )
        return {
            "as_of": cutoff.isoformat(),
            "currency": body.currency,
            "start": utc_timestamp(body.start).isoformat(),
            "end": utc_timestamp(body.end).isoformat(),
            "dataset": body.dataset,
            **{key: str(value) for key, value in asdict(result).items()},
        }

    def allocation(
        portfolio_id: UUID,
        body: RehearsalRequest,
        cutoff: datetime,
    ) -> tuple[dict[str, object], Rehearsal, list[LedgerEntry]]:
        # Only the simulated ledger is reachable through these endpoints.
        records = ledger_store("simulated", read_only=True).entries(portfolio_id, as_of=cutoff)
        entries = [record.entry for record in records]
        changes = [
            (registered_listing(change.listing_id), Decimal(change.quantity))
            for change in body.changes
        ]
        ids = set(replay(entries).positions) | {listing.listing_id for listing, _ in changes}
        source = market()
        if source is None:
            raise ValueError("Market database does not exist")
        bars = source.latest_marks(body.dataset, ids, as_of=cutoff)
        result = rehearse(
            entries,
            changes,
            bars,
            fee=Money(Decimal(body.fee), Currency(body.currency)),
            slippage_bps=body.slippage_bps,
            as_of=cutoff,
            max_age=timedelta(hours=body.max_age_hours),
            limits=RiskLimits(body.max_position_bps, body.min_cash_bps),
        )

        def report(value: RiskAssessment) -> dict[str, object]:
            return {
                "cash": str(value.cash.amount),
                "equity": str(value.equity.amount),
                "positions": {str(id_): str(m.amount) for id_, m in value.positions.items()},
                "breaches": value.breaches,
            }

        digest = fingerprint(
            {
                "portfolio": str(portfolio_id),
                "request": body.model_dump(mode="json"),
                "entries": [asdict(record) for record in records],
                "marks": [asdict(result.marks[id_]) for id_ in sorted(result.marks)],
                "listings": [asdict(listing) for listing, _ in changes],
            }
        )
        return (
            {
                "fingerprint": digest,
                "ledger_input_ids": [str(record.entry.entry_id) for record in records],
                "as_of": cutoff.isoformat(),
                "dataset": body.dataset,
                "currency": body.currency,
                "before": report(result.before),
                "after": report(result.after),
                "limits_passed": not result.after.breaches,
                "fills": [
                    {
                        "listing_id": str(f.listing.listing_id),
                        "symbol": f.listing.symbol,
                        "quantity": str(f.quantity),
                        "price": str(f.price.amount),
                        "fee": body.fee,
                    }
                    for f in result.fills
                ],
                "marks": [
                    {
                        "listing_id": str(id_),
                        "close": b.close,
                        "end": b.end.isoformat(),
                        "available_at": b.available_at.isoformat(),
                        "start": b.start.isoformat(),
                        "open": b.open,
                        "high": b.high,
                        "low": b.low,
                        "volume": b.volume,
                    }
                    for id_, b in sorted(result.marks.items())
                ],
            },
            result,
            records,
        )

    @app.post("/api/rehearsal/{portfolio_id}")
    def preview_allocation(portfolio_id: UUID, body: RehearsalRequest) -> dict[str, object]:
        report, _, _ = allocation(portfolio_id, body, datetime.now(UTC))
        return report

    @app.get("/api/paper/{portfolio_id}")
    def paper_history(portfolio_id: UUID) -> list[object]:
        return [
            cast(object, json.loads(row))
            for row in ledger_store("simulated", read_only=True).paper_history(portfolio_id)
        ]

    @app.post("/api/paper/{portfolio_id}")
    def commit_paper(portfolio_id: UUID, body: PaperCommit) -> object:
        if not body.rationale.strip():
            raise ValueError("Record the reason for the simulated decision")
        request_key = fingerprint(body.model_dump(mode="json"))
        store = ledger_store("simulated", read_only=True)
        existing = store.confirmed_paper_receipt(portfolio_id, body.id, request_key)
        if existing is not None:
            return cast(object, json.loads(existing.payload))
        cutoff = datetime.now(UTC)
        report, result, records = allocation(portfolio_id, body.request, cutoff)
        if report["fingerprint"] != body.fingerprint:
            raise ValueError("Prices or portfolio changed; preview again before recording")
        if result.after.breaches:
            raise ValueError("Hypothetical risk limits breached; no fills recorded")
        entries = [
            LedgerEntry(
                Fill(
                    modeled_fill_id(body.id, fill.listing.listing_id),
                    fill.listing,
                    fill.quantity,
                    fill.price,
                    fill.fee,
                ),
                cutoff,
                cutoff,
            )
            for fill in result.fills
        ]
        payload = json.dumps(
            {
                **report,
                "id": str(body.id),
                "rationale": body.rationale,
                "request": body.request.model_dump(mode="json"),
                "entry_ids": [str(r.entry.entry_id) for r in entries],
                "mode": "modeled-close-rehearsal",
            },
            sort_keys=True,
        )
        receipt = PaperReceipt(body.id, portfolio_id, request_key, payload)
        saved = ledger_store("simulated").record_paper(receipt, entries, records)
        return cast(object, json.loads(saved.payload))

    @app.post("/api/portfolio/{ledger}")
    def create_book(ledger: Ledger, body: CreateBook) -> dict[str, str]:
        store = ledger_store(ledger)
        # Names are unique within a ledger, so retrying creation is safe.
        book = next((b for b in store.portfolios() if b.name == body.name), None)
        if book is None:
            book = store.create(body.name)
        return {"id": str(book.portfolio_id), "name": book.name, "ledger": ledger}

    @app.get("/api/portfolio/{ledger}/{portfolio_id}/entries")
    def transactions(
        ledger: Ledger, portfolio_id: UUID, as_of: datetime | None = None
    ) -> list[dict[str, str]]:
        result: list[dict[str, str]] = []
        for record in ledger_store(ledger, read_only=True).entries(
            portfolio_id, as_of=_cutoff(as_of)
        ):
            entry = record.entry
            row = {
                "id": str(entry.entry_id),
                "effective_at": record.effective_at.isoformat(),
                "available_at": record.available_at.isoformat(),
            }
            if isinstance(entry, CashMovement):
                row.update(
                    kind="cash",
                    amount=str(entry.amount.amount),
                    currency=entry.amount.currency.code,
                )
            elif isinstance(entry, CashDividend):
                row.update(
                    kind="dividend",
                    listing_id=str(entry.listing.listing_id),
                    symbol=entry.listing.symbol,
                    amount=str(entry.net.amount),
                    currency=entry.net.currency.code,
                    gross=str(entry.gross.amount),
                    withholding=str(entry.withholding.amount),
                    reference=entry.reference,
                )
            elif isinstance(entry, StockSplit):
                row.update(
                    kind="split",
                    listing_id=str(entry.listing.listing_id),
                    symbol=entry.listing.symbol,
                    quantity=f"{entry.new_shares} for {entry.old_shares}",
                    currency=entry.listing.currency.code,
                    reference=entry.reference,
                )
                if entry.cash_in_lieu is not None:
                    row.update(
                        disposed_shares=str(entry.cash_in_lieu.shares),
                        cash_in_lieu=str(entry.cash_in_lieu.proceeds.amount),
                        cash_in_lieu_currency=entry.cash_in_lieu.proceeds.currency.code,
                    )
            else:
                row.update(
                    kind="fill",
                    listing_id=str(entry.listing.listing_id),
                    symbol=entry.listing.symbol,
                    quantity=str(entry.quantity),
                    price=str(entry.price.amount),
                    currency=entry.price.currency.code,
                    fee=str(entry.fee.amount) if entry.fee else "0",
                    fee_currency=(
                        entry.fee.currency.code if entry.fee else entry.price.currency.code
                    ),
                )
            result.append(row)
        return result

    @app.post("/api/portfolio/{ledger}/{portfolio_id}/reconcile")
    def reconcile_book(
        ledger: Ledger, portfolio_id: UUID, body: ReconciliationPreview
    ) -> dict[str, object]:
        cutoff = _cutoff(body.as_of)
        statement_at = _cutoff(body.statement_at)
        return reconciliation_report(
            ledger_store(ledger, read_only=True),
            portfolio_id,
            body.content,
            as_of=cutoff,
            statement_at=statement_at,
        )

    @app.post("/api/portfolio/{ledger}/{portfolio_id}/cash")
    def record_cash(ledger: Ledger, portfolio_id: UUID, body: CashRecord) -> dict[str, int]:
        amount = Money(Decimal(body.amount), Currency(body.currency))
        if not amount.amount:
            raise ValueError("Cash movement must be nonzero")
        effective = _cutoff(body.effective_at)
        store = ledger_store(ledger)
        entry = CashMovement(body.entry_id, amount)
        return {"inserted": store.record(portfolio_id, entry, effective)}

    @app.post("/api/portfolio/{ledger}/{portfolio_id}/fill")
    def record_fill(ledger: Ledger, portfolio_id: UUID, body: FillRecord) -> dict[str, int]:
        listing = registered_listing(body.listing_id)
        effective = _cutoff(body.effective_at)
        entry = Fill(
            body.entry_id,
            listing,
            Decimal(body.quantity),
            Money(Decimal(body.price), listing.currency),
            Money(Decimal(body.fee), listing.currency),
        )
        return {"inserted": ledger_store(ledger).record(portfolio_id, entry, effective)}

    def statement_input(
        ledger: Ledger,
        portfolio_id: UUID,
        body: StatementPreview,
    ) -> tuple[Statement, int]:
        store = ledger_store(ledger, read_only=True)
        now = datetime.now(UTC)
        listings = (
            {
                r.listing.listing_id: r.listing
                for r in Registry(registry_path, read_only=True).listings()
            }
            if registry_path.is_file()
            else {}
        )
        statement = parse_statement(body.content, body.source, ledger, portfolio_id, listings, now)
        duplicates = store.preview_append(
            portfolio_id,
            (LedgerEntry(row.entry, row.effective_at, now) for row in statement.rows),
            as_of=now,
        )
        return statement, duplicates

    @app.post("/api/portfolio/{ledger}/{portfolio_id}/statement-preview")
    def preview_statement(
        ledger: Ledger,
        portfolio_id: UUID,
        body: StatementPreview,
    ) -> dict[str, object]:
        statement, duplicates = statement_input(ledger, portfolio_id, body)
        return {
            "fingerprint": statement.fingerprint(),
            "rows": [r.payload() for r in statement.rows],
            "duplicates": duplicates,
            "new_entries": len(statement.rows) - duplicates,
        }

    @app.post("/api/portfolio/{ledger}/{portfolio_id}/statement-import")
    def import_statement(
        ledger: Ledger,
        portfolio_id: UUID,
        body: StatementImport,
    ) -> dict[str, int]:
        statement, _ = statement_input(ledger, portfolio_id, body)
        if statement.fingerprint() != body.fingerprint:
            raise ValueError("Statement changed since preview; review it again")
        # Archive evidence first; its existence alone does not mean a ledger commit occurred.
        statement.archive(data_dir)
        return {
            "inserted": ledger_store(ledger).record_many(
                portfolio_id, ((r.entry, r.effective_at) for r in statement.rows)
            )
        }

    @app.get("/api/operations")
    def operational_status() -> dict[str, object]:
        now = datetime.now(UTC)
        path = data_dir / "operations.sqlite"
        ops = Operations(path, read_only=True) if path.is_file() else None
        settings = ops.settings() if ops else {}
        watchlist = settings.get(WATCHLIST_KEY, "")
        members = (
            Registry(registry_path, read_only=True).watchlists().get(watchlist, [])
            if registry_path.is_file()
            else []
        )
        mappings = provider_mappings(data_dir, AlphaVantage.name)
        return {
            "watchlist": watchlist,
            "mapped": sum(id_ in mappings for id_ in members),
            "members": len(members),
            "key_configured": bool(os.environ.get("ALPHA_VANTAGE_API_KEY")),
            "used": ops.used(AlphaVantage.name, now) if ops else 0,
            "limit": AlphaVantage.daily_limit,
            "as_of": now.isoformat(),
            "heartbeat": settings.get("worker.heartbeat"),
            "status": settings.get("worker.status", "No worker cycle recorded"),
            "backup_status": settings.get("backup.status", "No automatic backup check recorded"),
            "public_sources": source_status(settings),
            "backups": backup_names(data_dir),
            "requests": [
                {
                    "provider": item.provider,
                    "listing_id": str(item.listing_id),
                    "started_at": item.started_at,
                    "status": item.status,
                    "inserted": item.inserted,
                }
                for item in ops.recent()
            ]
            if ops
            else [],
        }

    @app.post("/api/operations/schedule")
    def set_schedule(body: Schedule) -> dict[str, str]:
        if body.watchlist and (
            not registry_path.is_file()
            or body.watchlist not in Registry(registry_path, read_only=True).watchlists()
        ):
            raise ValueError("Select an existing watchlist or pause acquisition")
        Operations(data_dir / "operations.sqlite").set_setting(WATCHLIST_KEY, body.watchlist)
        return {"watchlist": body.watchlist}

    @app.post("/api/operations/public-schedule")
    def set_public_schedule(body: PublicSchedule) -> dict[str, bool]:
        Operations(data_dir / "operations.sqlite").set_setting(
            f"public.{body.source}.enabled", "1" if body.enabled else "0"
        )
        return {"enabled": body.enabled}

    @app.post("/api/operations/backup")
    def backup(_: Confirmed) -> dict[str, str | None]:
        try:
            return {"name": backup_local(data_dir, artifacts_dir)}
        except (OSError, sqlite3.Error, ValueError):
            raise HTTPException(409, "Local backup failed; check storage and permissions") from None

    @app.get("/api/provider-mappings/{provider}")
    def mappings_for_provider(provider: Literal["alpha-vantage"]) -> list[dict[str, str]]:
        mappings = provider_mappings(data_dir, provider)
        return [
            {"listing_id": str(id_), "symbol": symbol}
            for id_, symbol in sorted(mappings.items(), key=lambda item: (item[1], str(item[0])))
        ]

    @app.post("/api/download")
    def download(body: Download) -> dict[str, object]:
        listing = registered_listing(body.listing_id)
        key = os.environ.get("ALPHA_VANTAGE_API_KEY")
        if not key:
            raise ValueError("Load the Alpha Vantage key on the server via .env")
        try:
            count, observed = import_daily(
                AlphaVantage(key), body.symbol, listing.listing_id, market_path
            )
        except QuotaExceeded as exc:
            raise HTTPException(429, str(exc)) from None
        except ImportRejected as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, sqlite3.Error):
            raise HTTPException(409, "Import storage failed; check disk and permissions.") from None
        except (ValueError, RuntimeError, csv.Error):
            raise HTTPException(400, "Import validation failed; check provider data.") from None
        return {"inserted": count, "observed_at": observed.isoformat()}

    @app.post("/api/experiments")
    def freeze(body: Freeze) -> dict[str, str]:
        history = read_history(body.dataset, body.listing_id, body.start, body.end, body.as_of)
        if not history.bars or _history_payload(history)["fingerprint"] != body.fingerprint:
            raise ValueError("History is empty or changed; reload it before freezing")
        filename = f"experiment-{uuid4()}.json"
        save_experiment(artifacts_dir / filename, history)
        return {"name": filename}

    def experiment_paths() -> dict[str, Path]:
        return {
            path.relative_to(artifacts_dir).as_posix(): path
            for path in sorted(
                set(artifacts_dir.glob("experiment-*.json"))
                | set((artifacts_dir / "experiments").glob("*.json"))
            )
            if path.is_file()
            and not path.is_symlink()
            and path.resolve().is_relative_to(artifacts_dir.resolve())
        }

    @app.get("/api/experiments")
    def experiments() -> list[str]:
        return list(experiment_paths())

    @app.get("/api/experiment")
    def experiment(name: str) -> dict[str, object]:
        path = experiment_paths().get(name)
        if path is None:
            raise HTTPException(404, "Unknown local experiment")
        try:
            return _history_payload(load_experiment(path))
        except (ValueError, TypeError, KeyError, AttributeError, OSError):
            raise HTTPException(400, "Invalid frozen experiment") from None

    @app.get("/api/simulation/demo")
    def simulation() -> dict[str, object]:
        result = demo_simulation()
        return {
            "synthetic": True,
            "currency": result.initial_cash.currency.code,
            "initial_cash": str(result.initial_cash.amount),
            "points": [
                {"at": p.at.isoformat(), "equity": str(p.equity.amount)} for p in result.points
            ],
            "attempts": [
                {
                    "decision": a.decision.at.isoformat(),
                    "at": a.at.isoformat(),
                    "target": str(a.decision.target),
                    "status": a.status,
                    "quantity": str(a.fill.quantity) if a.fill else None,
                }
                for a in result.attempts
            ],
            "pending": str(result.pending.target) if result.pending else None,
        }

    @app.get("/api/simulation/portfolio-demo")
    def simulation_portfolio_demo(
        quantity: str = "10",
        threshold: str = "102",
        slippage_bps: int = 10,
    ) -> dict[str, object]:
        strategy, benchmark = portfolio_demo(Decimal(quantity), Decimal(threshold), slippage_bps)
        return {
            "synthetic": True,
            "strategy": portfolio_run_report(strategy),
            "benchmark": portfolio_run_report(benchmark),
        }

    def run_paths() -> dict[str, Path]:
        return {
            p.name: p
            for p in sorted(artifacts_dir.glob("run-*.json"), reverse=True)
            if p.is_file() and not p.is_symlink()
        }

    @app.get("/api/research/mean-reversion/preset")
    def mean_reversion_preset() -> dict[str, object]:
        # Version-controlled experiment specification, never provider data.
        path = Path("research/experiments/001-broad-market-mean.json")
        if not path.is_file():
            raise HTTPException(
                404, "First experiment preset is unavailable; start at project root"
            )
        raw: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Invalid experiment preset")
        return cast(dict[str, object], raw)

    @app.post("/api/research/mean-reversion")
    def mean_reversion(body: MeanReversionRun) -> dict[str, object]:
        # No archive, experiment persistence, backup, or ledger access. The user
        # explicitly requests this licensed, temporary historical research feed.
        parameters = Parameters(
            tuple(body.windows),
            body.entry_z,
            body.max_hold,
            body.cost_bps,
            body.hurdle,
            body.min_samples,
        )
        if body.split is not None and not body.start < body.split < body.end:
            raise ValueError("Holdout start must be inside the requested history")
        sessions, observed_at = fetch_sessions(body.symbol, body.start, body.end)
        comparisons = compare_windows(sessions, parameters, body.split) if body.split else ()
        result = comparisons[0].holdout if comparisons else run_mean_reversion(sessions, parameters)

        def summary(period: Result) -> dict[str, object]:
            return {
                "start": period.start,
                "end": period.end,
                "strategy_return": period.strategy_return,
                "benchmark_return": period.benchmark_return,
                "max_drawdown": period.max_drawdown,
                "benchmark_drawdown": period.benchmark_drawdown,
                "invested_fraction": period.invested_fraction,
                "closed_trades": len(period.trades),
            }

        return {
            "source": "massive:daily:raw:retrospective",
            "observed_at": observed_at,
            "expires_on": os.environ.get("MASSIVE_RESEARCH_UNTIL"),
            "symbol": body.symbol,
            "parameters": asdict(parameters),
            "split": body.split,
            "comparisons": [
                {
                    "windows": c.windows,
                    "development": summary(c.development),
                    "holdout": summary(c.holdout),
                }
                for c in comparisons
            ],
            "result": asdict(result),
        }

    @app.get("/api/research/runs")
    def research_runs() -> list[str]:
        return list(run_paths())

    @app.get("/api/research/run")
    def research_run(name: str) -> dict[str, object]:
        path = run_paths().get(name)
        if path is None:
            raise HTTPException(404, "Unknown local research run")
        try:
            decoded: object = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(decoded, dict):
                raise ValueError("Unknown research run format")
            result = cast(dict[str, object], decoded)
            if result.get("format_version") != 1:
                raise ValueError("Unknown research run format")
            return result
        except (ValueError, TypeError, OSError):
            raise HTTPException(400, "Invalid research run artifact") from None

    @app.post("/api/research/run")
    def execute_research(body: ResearchRun) -> dict[str, object]:
        # Freeze parameters, exact input fingerprints, metadata and outcomes.
        # No dynamic code execution or reliance on current registry after the run.
        paths = experiment_paths()
        result: dict[str, object] = {
            "format_version": 1,
            "engine": "aligned-portfolio-v1",
            "strategy_id": "fixed-share-threshold-v1",
            "synthetic": False,
            "created_at": datetime.now(UTC).isoformat(),
            "parameters": body.model_dump(mode="json", exclude={"confirmed"}),
            "inputs": [],
            "listings": [],
            "status": "failed",
        }
        try:
            if len(set(body.experiments)) != len(body.experiments):
                raise ValueError("Select distinct frozen inputs")
            if any(name not in paths for name in body.experiments):
                raise ValueError("Unknown frozen input")
            histories = [load_experiment(paths[name]) for name in body.experiments]
            result["synthetic"] = any(h.dataset.startswith("synthetic:") for h in histories)
            result["inputs"] = [
                {
                    "name": name,
                    "fingerprint": _history_payload(history)["fingerprint"],
                    "dataset": history.dataset,
                    "listing_id": str(history.listing_id),
                }
                for name, history in zip(body.experiments, histories, strict=True)
            ]
            listings = {h.listing_id: registered_listing(h.listing_id) for h in histories}
            result["listings"] = [
                {
                    "listing_id": str(item.listing_id),
                    "instrument_id": str(item.instrument_id),
                    "symbol": item.symbol,
                    "venue": item.venue_mic,
                    "currency": item.currency.code,
                }
                for item in listings.values()
            ]
            if sum(len(h.bars) for h in histories) > 20_000:
                raise ValueError("Run exceeds 20,000 observations")
            quantity, threshold = Decimal(body.quantity), Decimal(body.threshold)
            if (
                not quantity.is_finite()
                or quantity <= 0
                or not threshold.is_finite()
                or threshold <= 0
            ):
                raise ValueError("Quantity and threshold must be positive and finite")
            currency = next(iter(listings.values())).currency
            initial = Money(Decimal(body.initial_cash), currency)
            fee = Money(Decimal(body.fee), currency)
            wait = timedelta(hours=body.max_wait_hours)
            strategy = simulate_portfolio(
                histories,
                listings,
                lambda bars, _: threshold_targets(bars, quantity, threshold),
                initial_cash=initial,
                fee=fee,
                slippage_bps=body.slippage_bps,
                max_wait=wait,
            )
            benchmark = simulate_portfolio(
                histories,
                listings,
                lambda bars, _: dict.fromkeys(bars, quantity),
                initial_cash=initial,
                fee=fee,
                slippage_bps=body.slippage_bps,
                max_wait=wait,
            )
            result.update(
                status="complete",
                strategy=portfolio_run_report(strategy),
                benchmark=portfolio_run_report(benchmark),
            )
        except (ValueError, DecimalException, TypeError, KeyError, OSError, AttributeError) as exc:
            # Known domain validation errors are actionable. Do not expose arbitrary
            # filesystem paths or malformed artifact internals to the GUI.
            result["error"] = str(exc) if type(exc) is ValueError else "Invalid research input"
        name = f"run-{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}-{uuid4().hex[:8]}.json"
        write_private(artifacts_dir / name, json.dumps(result, indent=2, allow_nan=False) + "\n")
        return {"name": name, **result}

    def ledger_listings() -> list[Listing]:
        """Include closed positions; preserve each historical identity for checks."""
        found: list[Listing] = []
        cutoff = datetime.now(UTC)
        for ledger in ("manual", "simulated"):
            path = data_dir / f"{ledger}-portfolios.sqlite"
            if path.is_file():
                store = PortfolioStore(path, read_only=True)
                for book in store.portfolios():
                    found.extend(
                        item.entry.listing
                        for item in store.entries(book.portfolio_id, as_of=cutoff)
                        if isinstance(item.entry, (Fill, CashDividend))
                    )
        return found

    @app.get("/api/registry/candidates")
    def candidates() -> list[dict[str, str]]:
        # Do not infer asset class from a ledger record or guess missing metadata.
        registered: set[ListingId] = (
            {r.listing.listing_id for r in Registry(registry_path, read_only=True).listings()}
            if registry_path.is_file()
            else set()
        )
        found: dict[ListingId, Listing] = {}
        conflicts: set[ListingId] = set()
        for item in ledger_listings():
            previous = found.get(item.listing_id)
            if previous is not None and (
                previous.instrument_id != item.instrument_id
                or previous.currency != item.currency
                or previous.venue_mic != item.venue_mic
            ):
                conflicts.add(item.listing_id)
            found[item.listing_id] = item
        return [
            {
                "listing_id": str(id_),
                "instrument_id": str(item.instrument_id),
                "symbol": item.symbol,
                "venue": item.venue_mic,
                "currency": item.currency.code,
            }
            for id_, item in found.items()
            if id_ not in registered and id_ not in conflicts
        ]

    @app.get("/api/registry")
    def registry() -> dict[str, object]:
        if not registry_path.is_file():
            return {"listings": [], "watchlists": {}}
        store = Registry(registry_path, read_only=True)
        return {
            "listings": [_reference(item) for item in store.listings()],
            "watchlists": {
                name: [str(id_) for id_ in ids] for name, ids in store.watchlists().items()
            },
        }

    @app.post("/api/registry")
    def register(body: Registration) -> dict[str, str]:
        record = ReferenceListing(
            Listing(
                ListingId(body.listing_id),
                InstrumentId(body.instrument_id),
                body.symbol,
                body.venue,
                Currency(body.currency),
            ),
            body.asset_class,
        )
        # Existing ledger IDs carry stronger evidence than current reference labels.
        new = record.listing
        for old in ledger_listings():
            if old.listing_id == new.listing_id and (
                old.instrument_id != new.instrument_id
                or old.currency != new.currency
                or old.venue_mic != new.venue_mic
            ):
                raise ValueError("Listing identity conflicts with an existing ledger")
        Registry(registry_path).register(record)
        return _reference(record)

    @app.post("/api/watchlist")
    def membership(body: Membership) -> dict[str, bool]:
        Registry(registry_path).set_member(
            body.name, ListingId(body.listing_id), included=body.included
        )
        return {"ok": True}

    if frontend_dist is not None:
        if not (frontend_dist / "index.html").is_file():
            raise ValueError("Build the frontend before enabling built workspace mode")
        # Only the explicit compiled frontend directory, never project root or data.
        app.mount("/", StaticFiles(directory=frontend_dist, html=True), name="workspace")
    return app


app = create_app(
    frontend_dist=Path("frontend/dist") if os.environ.get("QUANT_SERVE_FRONTEND") == "1" else None
)
