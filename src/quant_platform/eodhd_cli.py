# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Plan and acquire confirmed local EODHD inventory or dated history."""

import argparse
import csv
import io
import json
import os
import shutil
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import sleep
from typing import Literal, Protocol, TypedDict
from uuid import UUID

from quant_platform.data.eodhd import (
    MAX_BYTES,
    Eodhd,
    EodhdRejected,
    HistoricalRequest,
    HistoricalResponse,
    InventoryListing,
    key_configured,
    parse_response,
)
from quant_platform.data.eodhd_archive import REQUEST_SPACING, ArchiveRights, EodhdArchive
from quant_platform.data.eodhd_review import (
    inventory_page,
    price_session_counts,
    review_archive,
    review_history_bundle,
    review_history_overlap,
    review_receipt,
    verified_response,
)
from quant_platform.data.registry import Registry
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.money import Currency
from quant_platform.local_inputs import read_regular_file

HISTORIAN_CUTOFF = datetime(2026, 12, 29, tzinfo=UTC)
MIN_FREE_BYTES = 128 * 1024 * 1024
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_BATCH_ROWS = 10_000
MAX_REVIEW_ROWS = 50
MANIFEST_HEADER = ["listing_id", "symbol", "endpoint", "start", "end", "cost_units"]
BINDINGS_HEADER = ["receipt_id", "code", "listing_id", "start", "end"]
CALENDARS = ("XNYS", "XTSE")
HISTORY_ENDPOINTS: tuple[Literal["eod", "div", "splits"], ...] = ("eod", "div", "splits")
MAX_BINDING_RECEIPTS = 32
Tier = Literal["free", "historian"]


@dataclass(frozen=True, slots=True)
class BatchRow:
    number: int
    listing_id: ListingId
    request: HistoricalRequest
    units: int
    calendar: str | None = None
    price_currency: Currency | None = None


class InventoryFetcher(Protocol):
    def account_headroom(self) -> int: ...

    def fetch(self, request: HistoricalRequest) -> HistoricalResponse: ...


class InventoryReport(TypedDict):
    receipt_id: int
    normalized_rows: int
    quota_units_reserved: int


def acquire_inventory(
    archive: EodhdArchive,
    request: HistoricalRequest,
    *,
    api_key: str,
    tier: Literal["free", "historian"],
    units: int,
    daily_limit: int,
    confirmed: bool,
    source: InventoryFetcher,
) -> InventoryReport:
    """Confirm the exact scope and reserve quota before sending a single request."""
    return _acquire(
        archive,
        request,
        api_key=api_key,
        tier=tier,
        units=units,
        daily_limit=daily_limit,
        confirmed=confirmed,
        source=source,
    )


def _check_history(
    archive: EodhdArchive, request: HistoricalRequest, listing_id: ListingId
) -> None:
    _check_dates(request)
    if not _read_registry(archive).has_listing(listing_id):
        raise EodhdRejected("listing_not_registered")


def _check_dates(request: HistoricalRequest) -> None:
    request.target()
    if request.start is None or request.end is None:
        raise EodhdRejected("dated_request_required")
    if request.end >= datetime.now(UTC).date():
        raise EodhdRejected("historical_end_required")


def _read_registry(archive: EodhdArchive) -> Registry:
    try:
        return Registry(archive.path.parent / "registry.sqlite", read_only=True)
    except FileNotFoundError:
        raise EodhdRejected("listing_not_registered") from None


def _check_quota(tier: Tier, units: int, daily_limit: int) -> None:
    if not 1 <= units <= daily_limit <= (20 if tier == "free" else 30_000):
        raise EodhdRejected("invalid_quota_budget")


def _check_request_time(tier: Tier, reference_at: datetime) -> datetime:
    now = datetime.now(UTC)
    if tier == "historian" and now >= HISTORIAN_CUTOFF:
        raise EodhdRejected("historian_access_expired")
    if now.date() != reference_at.date():
        raise EodhdRejected("quota_day_changed")
    if now < reference_at:
        raise EodhdRejected("acquisition_clock_regressed")
    return now


def _pace_request(
    archive: EodhdArchive, reservation: str, tier: Tier, reference_at: datetime
) -> datetime:
    before_write = _check_request_time(tier, reference_at)
    start_before = before_write + REQUEST_SPACING
    # A restart must wait a full interval even if the journal write takes
    # nearly the entire permitted startup window.
    archive.extend_cooldown(reservation, start_before + REQUEST_SPACING)
    now = _check_request_time(tier, before_write)
    if now >= start_before:
        raise EodhdRejected("acquisition_pacing_elapsed")
    return now


def _request_headroom(source: InventoryFetcher) -> int:
    try:
        return source.account_headroom()
    except EodhdRejected as exc:
        exc.request_stage = "account_meter"
        raise


def _request_data(source: InventoryFetcher, request: HistoricalRequest) -> HistoricalResponse:
    try:
        return source.fetch(request)
    except EodhdRejected as exc:
        exc.request_stage = "data_request"
        raise


def _acquire(
    archive: EodhdArchive,
    request: HistoricalRequest,
    *,
    api_key: str,
    tier: Literal["free", "historian"],
    units: int,
    daily_limit: int,
    confirmed: bool,
    source: InventoryFetcher,
    listing_id: ListingId | None = None,
    batch_started_at: datetime | None = None,
) -> InventoryReport:
    if not confirmed:
        raise EodhdRejected("confirmation_required")
    if tier not in ("free", "historian"):
        raise EodhdRejected("invalid_archive_rights")
    if listing_id is None and request.endpoint not in ("exchanges-list", "exchange-symbol-list"):
        raise EodhdRejected("inventory_request_required")
    path, _ = request.target()
    if not key_configured(api_key):
        raise EodhdRejected("credential_not_configured")
    if api_key in path or (listing_id is not None and api_key in str(listing_id)):
        raise EodhdRejected("credential_in_archive_input")
    _check_quota(tier, units, daily_limit)
    if tier == "historian" and datetime.now(UTC) >= HISTORIAN_CUTOFF:
        raise EodhdRejected("historian_access_expired")
    if listing_id is not None:
        _check_history(archive, request, listing_id)
    with archive.acquisition_lock():
        if listing_id is not None:
            checkpoint = archive.history_checkpoint(request, listing_id)
            if checkpoint is not None:
                receipt_id, rows = checkpoint
                return {
                    "receipt_id": receipt_id,
                    "normalized_rows": rows,
                    "quota_units_reserved": 0,
                }
        if shutil.disk_usage(archive.path.parent).free < MIN_FREE_BYTES:
            raise EodhdRejected("insufficient_disk_space")
        at = (
            datetime.now(UTC)
            if batch_started_at is None
            else _check_request_time(tier, batch_started_at)
        )
        if tier == "historian" and at >= HISTORIAN_CUTOFF:
            raise EodhdRejected("historian_access_expired")
        reservation = archive.reserve(at, units=units, daily_limit=daily_limit)
        try:
            meter_at = _pace_request(archive, reservation, tier, at)
            if _request_headroom(source) < units:
                raise EodhdRejected("account_quota_exhausted")
            sleep(REQUEST_SPACING.total_seconds())
            _pace_request(archive, reservation, tier, meter_at)
            result = _request_data(source, request)
        except EodhdRejected as exc:
            now = datetime.now(UTC)
            delay = timedelta(minutes=15) if str(exc) == "rate_limited" else REQUEST_SPACING
            until = now + delay
            if exc.retry_at is not None:
                until = max(until, exc.retry_at)
            archive.extend_cooldown(reservation, until)
            raise
        archive.extend_cooldown(reservation, datetime.now(UTC) + REQUEST_SPACING)
        if result.request != request:
            raise EodhdRejected(
                "inventory_request_mismatch" if listing_id is None else "history_request_mismatch"
            )
        receipt = archive.append(
            result, api_key=api_key, rights=ArchiveRights(tier, at), listing_id=listing_id
        )
        return {
            "receipt_id": receipt,
            "normalized_rows": len(result.observations),
            "quota_units_reserved": units,
        }


def _read_local_file(path: Path, max_bytes: int, error: str) -> bytes:
    try:
        return read_regular_file(path, max_bytes=max_bytes)
    except ValueError:
        raise EodhdRejected(error) from None


def _review_columns(header: list[str]) -> bool:
    return header in ([], ["calendar"], ["calendar", "price_currency"])


def _review_currency(value: str, error: str) -> Currency | None:
    try:
        return Currency(value) if value else None
    except ValueError:
        raise EodhdRejected(error) from None


def _read_manifest(path: Path) -> tuple[str, list[BatchRow]]:
    payload = _read_local_file(path, MAX_MANIFEST_BYTES, "invalid_manifest")
    try:
        reader = csv.reader(io.StringIO(payload.decode("utf-8"), newline=""), strict=True)
        header = next(reader, None)
        if (
            header is None
            or header[: len(MANIFEST_HEADER)] != MANIFEST_HEADER
            or not _review_columns(header[len(MANIFEST_HEADER) :])
        ):
            raise EodhdRejected("invalid_manifest")
        review_columns = header[len(MANIFEST_HEADER) :]
        rows: list[BatchRow] = []
        for number, fields in enumerate(reader, 1):
            if number > MAX_BATCH_ROWS or len(fields) != len(header):
                raise EodhdRejected("invalid_manifest")
            identity, symbol, endpoint, start, end, units = fields[: len(MANIFEST_HEADER)]
            if endpoint not in ("eod", "div", "splits"):
                raise EodhdRejected("invalid_manifest")
            calendar = fields[len(MANIFEST_HEADER)] if review_columns else None
            allowed_calendars = CALENDARS if endpoint == "eod" else ("",)
            if review_columns and calendar not in allowed_calendars:
                raise EodhdRejected("invalid_manifest_calendar")
            currency = None
            if len(review_columns) == 2:
                currency = _review_currency(fields[-1], "invalid_manifest_price_currency")
                if currency is not None and endpoint != "eod":
                    raise EodhdRejected("invalid_manifest_price_currency")
            if not (units.isascii() and units.isdecimal() and len(units) <= 6):
                raise EodhdRejected("invalid_manifest")
            request = HistoricalRequest(
                endpoint, symbol, date.fromisoformat(start), date.fromisoformat(end)
            )
            rows.append(
                BatchRow(
                    number,
                    ListingId(UUID(identity)),
                    request,
                    int(units),
                    calendar or None,
                    currency,
                )
            )
    except EodhdRejected:
        raise
    except (csv.Error, ValueError):
        raise EodhdRejected("invalid_manifest") from None
    if not rows:
        raise EodhdRejected("invalid_manifest")
    return sha256(payload).hexdigest(), rows


def _prepare_batch(archive: EodhdArchive, args: "_Args") -> str:
    if not args.confirm:
        raise EodhdRejected("confirmation_required")
    payload = _read_local_file(args.bindings, MAX_MANIFEST_BYTES, "invalid_bindings")
    bindings: list[tuple[int, str, ListingId, date, date, str | None, Currency | None]] = []
    selected: dict[int, dict[str, int]] = {}
    max_bindings = MAX_BATCH_ROWS // len(HISTORY_ENDPOINTS)
    try:
        reader = csv.reader(io.StringIO(payload.decode("utf-8"), newline=""), strict=True)
        header = next(reader, None)
        if (
            header is None
            or header[: len(BINDINGS_HEADER)] != BINDINGS_HEADER
            or not _review_columns(header[len(BINDINGS_HEADER) :])
        ):
            raise EodhdRejected("invalid_bindings")
        review_columns = header[len(BINDINGS_HEADER) :]
        for number, fields in enumerate(reader, 1):
            if number > max_bindings or len(fields) != len(header):
                raise EodhdRejected("invalid_bindings")
            receipt, code, identity, start, end = fields[: len(BINDINGS_HEADER)]
            calendar = fields[len(BINDINGS_HEADER)] if review_columns else None
            if review_columns and calendar not in CALENDARS:
                raise EodhdRejected("invalid_bindings_calendar")
            currency = (
                _review_currency(fields[-1], "invalid_bindings_price_currency")
                if len(review_columns) == 2
                else None
            )
            if not (receipt.isascii() and receipt.isdecimal() and len(receipt) <= 19):
                raise EodhdRejected("invalid_bindings")
            receipt_id = int(receipt)
            if not 1 <= receipt_id <= 2**63 - 1:
                raise EodhdRejected("invalid_receipt_id")
            bindings.append(
                (
                    receipt_id,
                    code,
                    ListingId(UUID(identity)),
                    date.fromisoformat(start),
                    date.fromisoformat(end),
                    calendar,
                    currency,
                )
            )
            selected.setdefault(receipt_id, {})[code] = 0
    except EodhdRejected:
        raise
    except (csv.Error, ValueError):
        raise EodhdRejected("invalid_bindings") from None
    if not 1 <= len(selected) <= MAX_BINDING_RECEIPTS:
        raise EodhdRejected("invalid_bindings")

    exchanges: dict[int, str] = {}
    for receipt_id, counts in selected.items():
        response = verified_response(archive, receipt_id)
        exchange = response.request.code
        if response.request.endpoint != "exchange-symbol-list" or exchange is None:
            raise EodhdRejected("symbol_inventory_receipt_required")
        exchanges[receipt_id] = exchange
        for observation in response.observations:
            if isinstance(observation, InventoryListing) and observation.code in counts:
                counts[observation.code] += 1

    costs = (args.eod_units, args.div_units, args.splits_units)
    rows: list[BatchRow] = []
    for receipt_id, code, listing_id, start, end, calendar, currency in bindings:
        if selected[receipt_id][code] != 1:
            raise EodhdRejected("inventory_code_missing_or_ambiguous")
        symbol = f"{code}.{exchanges[receipt_id]}"
        for endpoint, units in zip(HISTORY_ENDPOINTS, costs, strict=True):
            request = HistoricalRequest(endpoint, symbol, start, end)
            venue = calendar if endpoint == "eod" else None
            price_currency = currency if endpoint == "eod" else None
            rows.append(BatchRow(len(rows) + 1, listing_id, request, units, venue, price_currency))

    _pending_rows(archive, rows, args.tier, args.daily_limit)
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow([*MANIFEST_HEADER, *review_columns])
    for row in rows:
        request = row.request
        output_fields: tuple[object, ...] = (
            row.listing_id,
            request.code,
            request.endpoint,
            request.start,
            request.end,
            row.units,
        )
        if review_columns:
            output_fields = (*output_fields, row.calendar)
        if len(review_columns) == 2:
            currency_code = row.price_currency.code if row.price_currency else None
            output_fields = (*output_fields, currency_code)
        writer.writerow(output_fields)
    return output.getvalue()


def _pending_rows(
    archive: EodhdArchive, rows: list[BatchRow], tier: Tier, daily_limit: int
) -> tuple[list[BatchRow], int]:
    registered = {record.listing.listing_id for record in _read_registry(archive).listings()}
    by_listing: dict[ListingId, str] = {}
    by_symbol: dict[str, ListingId] = {}
    seen: set[HistoricalRequest] = set()
    for row in rows:
        _check_dates(row.request)
        _check_quota(tier, row.units, daily_limit)
        if row.listing_id not in registered:
            raise EodhdRejected("listing_not_registered")
        symbol = row.request.code
        assert symbol is not None
        if (
            by_listing.setdefault(row.listing_id, symbol) != symbol
            or by_symbol.setdefault(symbol, row.listing_id) != row.listing_id
        ):
            raise EodhdRejected("history_binding_conflict")
        if row.request in seen:
            raise EodhdRejected("duplicate_manifest_request")
        seen.add(row.request)
    checkpoints = archive.batch_checkpoints([(row.request, row.listing_id) for row in rows])
    pending = [row for row in rows if row.request not in checkpoints]
    empty = sum(count == 0 for _, count in checkpoints.values())
    return pending, empty


def _run_batch(
    archive: EodhdArchive, pending: list[BatchRow], args: "_Args"
) -> tuple[int, int | None, str | None]:
    started_at = datetime.now(UTC)
    api_key = os.environ.get("EODHD_API_KEY") or ""
    source = Eodhd(api_key)
    # Validate all remaining identities against the active token before any request.
    for row in pending:
        path, _ = row.request.target()
        if api_key in path or api_key in str(row.listing_id):
            raise EodhdRejected("credential_in_archive_input")
    fetched = 0
    for row in pending[: args.max_requests]:
        try:
            if fetched:
                now = _check_request_time(args.tier, started_at)
                used, blocked_until = archive.quota_status(now)
                if used + row.units > args.daily_limit:
                    raise EodhdRejected("daily_quota_exhausted")
                if blocked_until is not None and blocked_until > now:
                    delay = (blocked_until - now).total_seconds()
                    if delay > 60:
                        raise EodhdRejected("acquisition_cooldown")
                    sleep(delay)
            result = _acquire(
                archive,
                row.request,
                api_key=api_key,
                tier=args.tier,
                units=row.units,
                daily_limit=args.daily_limit,
                confirmed=True,
                source=source,
                listing_id=row.listing_id,
                batch_started_at=started_at,
            )
        except EodhdRejected as exc:
            return fetched, row.number, str(exc)
        fetched += int(result["quota_units_reserved"] > 0)
    return fetched, None, None


def _review_batch_actions(
    archive: EodhdArchive,
    row: BatchRow,
    price_id: int,
    scopes: set[tuple[HistoricalRequest, ListingId]],
    venue: str,
    *,
    through_receipt: int | None,
    check_revisions: bool,
) -> dict[str, object]:
    missing: dict[str, str] = {}
    receipts: dict[str, int] = {}
    for endpoint in HISTORY_ENDPOINTS[1:]:
        request = replace(row.request, endpoint=endpoint)
        if (request, row.listing_id) not in scopes:
            missing[endpoint] = "not_in_manifest"
            continue
        checkpoint = archive.history_checkpoint(
            request, row.listing_id, through_receipt=through_receipt
        )
        if checkpoint is None:
            missing[endpoint] = "pending"
        else:
            receipts[endpoint] = checkpoint[0]
    if missing:
        report: dict[str, object] = {
            "row": row.number,
            "missing_action_receipts": missing,
            "bundle_consistency": "missing_action_receipts",
        }
        if row.calendar is not None:
            report["calendar"] = row.calendar
        return report
    bundle = review_history_bundle(
        archive,
        price_id=price_id,
        dividend_id=receipts["div"],
        split_id=receipts["splits"],
        venue=venue,
        price_currency=row.price_currency,
        revision_ceiling=through_receipt if check_revisions else None,
    )
    return {"row": row.number, **bundle}


def _review_batch_overlap(
    archive: EodhdArchive,
    row: BatchRow,
    receipt: int | None,
    rows: list[BatchRow],
    price_rows: dict[tuple[HistoricalRequest, ListingId], BatchRow],
    *,
    calendar: str | None,
    through_receipt: int,
    prior_before: int | None,
    check_revisions: bool,
) -> dict[str, object] | None:
    request = row.request
    assert request.start is not None and request.end is not None
    candidates: list[BatchRow] = []
    for index in range((prior_before or row.number) - 2, -1, -1):
        prior = rows[index]
        other = prior.request
        if (
            prior.listing_id != row.listing_id
            or other.endpoint != request.endpoint
            or other.code != request.code
            or other == request
            or other.start is None
            or other.end is None
            or max(other.start, request.start) > min(other.end, request.end)
        ):
            continue
        candidates.append(prior)
        if len(candidates) == 2:
            break
    if not candidates:
        return None

    prior = candidates[0]
    prior.request.target()
    report: dict[str, object] = {"row": row.number, "prior_row": prior.number}
    if len(candidates) == 2:
        report["next_prior_before"] = prior.number
    if receipt is None:
        return {**report, "status": "current_receipt_pending"}
    current_price = price_rows.get((replace(request, endpoint="eod"), row.listing_id))
    prior_price = price_rows.get((replace(prior.request, endpoint="eod"), prior.listing_id))
    current_calendar = calendar or (current_price.calendar if current_price else None)
    prior_calendar = calendar or (prior_price.calendar if prior_price else None)
    if current_calendar is None or current_calendar != prior_calendar:
        return {**report, "status": "overlap_calendar_unavailable_or_mismatched"}
    current_currency = current_price.price_currency if current_price else None
    prior_currency = prior_price.price_currency if prior_price else None
    if (
        current_currency is not None
        and prior_currency is not None
        and current_currency != prior_currency
    ):
        return {**report, "status": "overlap_price_currency_mismatch"}
    checkpoint = archive.history_checkpoint(
        prior.request, prior.listing_id, through_receipt=through_receipt
    )
    if checkpoint is None:
        return {**report, "status": "prior_receipt_pending"}
    if check_revisions:
        alternatives: dict[str, int] = {}
        for side, selected, selected_id in (
            ("prior", prior, checkpoint[0]),
            ("current", row, receipt),
        ):
            alternative_id = archive.differing_history_receipt(
                selected_id, through_receipt=through_receipt
            )
            if alternative_id is not None:
                verified_response(
                    archive, alternative_id, expected=(selected.request, selected.listing_id)
                )
                alternatives[side] = alternative_id
        if alternatives:
            verified_response(archive, checkpoint[0], expected=(prior.request, prior.listing_id))
            return {
                **report,
                "status": "revision_quarantined",
                "receipt_ids": [checkpoint[0], receipt],
                "alternative_receipt_ids": alternatives,
            }
    return {
        **report,
        "status": "reviewed",
        **review_history_overlap(
            archive,
            left_id=checkpoint[0],
            right_id=receipt,
            venue=current_calendar,
            price_currency=current_currency or prior_currency,
        ),
    }


def _review_batch(archive: EodhdArchive, args: "_Args") -> dict[str, object]:
    digest, rows = _read_manifest(args.manifest)
    if digest != args.manifest_sha256:
        raise EodhdRejected("manifest_digest_mismatch")
    if not 1 <= args.first_row <= len(rows) or not 1 <= args.limit <= MAX_REVIEW_ROWS:
        raise EodhdRejected("invalid_batch_review_range")
    if args.overlap_prior_before is not None and (
        not args.check_overlaps
        or args.limit != 1
        or not 2 <= args.overlap_prior_before < args.first_row
    ):
        raise EodhdRejected("invalid_overlap_prior_cursor")
    through_receipt = args.through_receipt
    if args.check_revisions and (
        not (args.check_actions or args.check_overlaps) or through_receipt is None
    ):
        raise EodhdRejected("revision_review_requires_actions_or_overlaps_and_receipt_ceiling")
    if args.check_overlaps and through_receipt is None:
        raise EodhdRejected("overlap_review_requires_receipt_ceiling")
    # Require an existing anchor so a future receipt cannot enter a pinned review.
    if through_receipt is not None and not archive.has_receipt(through_receipt):
        raise EodhdRejected("invalid_review_receipt_ceiling")
    has_manifest_calendars = any(row.calendar is not None for row in rows)
    if has_manifest_calendars and args.calendar is not None:
        raise EodhdRejected("manifest_calendar_override")
    if args.check_actions and args.calendar is None and not has_manifest_calendars:
        raise EodhdRejected("action_review_calendar_required")
    if args.check_overlaps and args.calendar is None and not has_manifest_calendars:
        raise EodhdRejected("overlap_review_calendar_required")
    scopes: set[tuple[HistoricalRequest, ListingId]] = set()
    if args.check_actions or args.check_overlaps:
        scopes = {(row.request, row.listing_id) for row in rows}
        if len(scopes) != len(rows):
            raise EodhdRejected("duplicate_manifest_request")
    overlap_price_rows = {
        (row.request, row.listing_id): row
        for row in rows
        if args.check_overlaps and row.request.endpoint == "eod"
    }
    page = rows[args.first_row - 1 : args.first_row - 1 + args.limit]
    verified = empty = pending = 0
    checked_prices = 0
    gaps: list[dict[str, int | str]] = []
    action_reviews: list[dict[str, object]] = []
    overlap_reviews: list[dict[str, object]] = []
    verified_ids: dict[int, int] = {}
    for row in page:
        try:
            row.request.target()
            checkpoint = archive.history_checkpoint(
                row.request, row.listing_id, through_receipt=through_receipt
            )
            receipt = checkpoint[0] if checkpoint is not None else None
            result = (
                verified_response(archive, receipt, expected=(row.request, row.listing_id))
                if receipt is not None
                else None
            )
            if (
                checkpoint is not None
                and result is not None
                and checkpoint[1] != len(result.observations)
            ):
                raise EodhdRejected("archive_metadata_mismatch")
            if args.check_overlaps and through_receipt is not None:
                overlap = _review_batch_overlap(
                    archive,
                    row,
                    receipt,
                    rows,
                    overlap_price_rows,
                    calendar=args.calendar,
                    through_receipt=through_receipt,
                    prior_before=args.overlap_prior_before,
                    check_revisions=args.check_revisions,
                )
                if overlap is not None:
                    overlap_reviews.append(overlap)
            if receipt is None or result is None:
                pending += 1
                if args.check_actions and row.request.endpoint == "eod":
                    action_reviews.append(
                        {"row": row.number, "bundle_consistency": "price_receipt_pending"}
                    )
                continue
            calendar = row.calendar or args.calendar
            if calendar is not None and row.request.endpoint == "eod":
                if args.check_actions:
                    action_reviews.append(
                        _review_batch_actions(
                            archive,
                            row,
                            receipt,
                            scopes,
                            calendar,
                            through_receipt=through_receipt,
                            check_revisions=args.check_revisions,
                        )
                    )
                expected, missing, unexpected, premature = price_session_counts(result, calendar)
                checked_prices += 1
                if missing or unexpected or premature:
                    gap: dict[str, int | str] = {
                        "row": row.number,
                        "expected_sessions": expected,
                        "missing_sessions": missing,
                        "unexpected_dates": unexpected,
                        "premature_price_sessions": premature,
                    }
                    if row.calendar is not None:
                        gap["calendar"] = row.calendar
                    gaps.append(gap)
        except EodhdRejected as exc:
            raise EodhdRejected(f"row_{row.number}_{exc}") from None
        except (OSError, sqlite3.Error, ValueError):
            raise EodhdRejected(f"row_{row.number}_review_failed") from None
        verified += 1
        verified_ids[row.number] = receipt
        empty += int(not result.observations)
    last = page[-1].number
    report: dict[str, object] = {
        "manifest_sha256": digest,
        "requests": len(rows),
        "first_row": args.first_row,
        "last_row": last,
        "next_row": last + 1 if last < len(rows) else None,
        "verified_receipts": verified,
        "empty_responses": empty,
        "pending": pending,
        "research_eligibility": "requires_independent_review",
    }
    if args.calendar is not None or has_manifest_calendars:
        report.update(
            calendar="manifest" if has_manifest_calendars else args.calendar,
            checked_price_receipts=checked_prices,
            price_gaps=gaps,
        )
    if args.check_actions:
        report["action_reviews"] = action_reviews
    if args.check_overlaps:
        report["overlap_reviews"] = overlap_reviews
    if through_receipt is not None:
        report.update(through_receipt=through_receipt, verified_receipt_ids=verified_ids)
    return report


def _quota_report(archive: EodhdArchive, tier: Tier, daily_limit: int) -> dict[str, object]:
    _check_quota(tier, 1, daily_limit)
    now = datetime.now(UTC)
    used, blocked_until = archive.quota_status(now)
    return {
        "tier": tier,
        "local_daily_quota_limit": daily_limit,
        "local_utc_day": now.date().isoformat(),
        "local_quota_units_reserved": used,
        "local_quota_units_remaining": max(0, daily_limit - used),
        "cooldown_until": (
            blocked_until.isoformat() if blocked_until and blocked_until > now else None
        ),
        "historian_closed": now >= HISTORIAN_CUTOFF,
    }


def _batch(archive: EodhdArchive, args: "_Args") -> bool:
    digest, rows = _read_manifest(args.manifest)
    running = args.command == "run-batch"
    if running:
        if not args.confirm:
            raise EodhdRejected("confirmation_required")
        if args.manifest_sha256 != digest:
            raise EodhdRejected("manifest_digest_mismatch")
        if not 1 <= args.max_requests <= MAX_BATCH_ROWS:
            raise EodhdRejected("invalid_request_cap")
    pending, empty = _pending_rows(archive, rows, args.tier, args.daily_limit)
    fetched, stopped_row, reason = (
        _run_batch(archive, pending, args) if running and pending else (0, None, None)
    )
    if running and pending:
        pending, empty = _pending_rows(archive, rows, args.tier, args.daily_limit)
    print(
        json.dumps(
            {
                "manifest_sha256": digest,
                "requests": len(rows),
                "completed": len(rows) - len(pending),
                "empty_responses": empty,
                "pending": len(pending),
                "estimated_pending_quota_units": sum(row.units for row in pending),
                **_quota_report(archive, args.tier, args.daily_limit),
                "available_bytes": shutil.disk_usage(archive.path.parent).free,
                "minimum_free_bytes": MIN_FREE_BYTES,
                "pending_raw_payload_ceiling_bytes": len(pending) * MAX_BYTES,
                "fetched_this_run": fetched,
                "stopped_row": stopped_row,
                "stop_reason": reason,
            }
        )
    )
    return reason is None


class _Args(argparse.Namespace):
    command: str
    data_dir: Path
    tier: Literal["free", "historian"]
    exchange: str | None
    inventory: Literal["active", "delisted"] | None
    response: Path
    cost_units: int
    daily_limit: int
    confirm: bool
    endpoint: Literal["eod", "div", "splits"]
    symbol: str
    listing_id: UUID
    start: date
    end: date
    manifest: Path
    manifest_sha256: str
    max_requests: int
    first_row: int
    bindings: Path
    eod_units: int
    div_units: int
    splits_units: int
    receipt_id: int
    price_receipt: int
    dividend_receipt: int
    split_receipt: int
    left_receipt: int
    right_receipt: int
    calendar: str | None
    price_currency: Currency | None
    check_actions: bool
    check_revisions: bool
    check_overlaps: bool
    overlap_prior_before: int | None
    code: str | None
    listing_type: str | None
    currency: str | None
    offset: int
    limit: int
    before: int | None
    through_receipt: int | None
    diagnose_request: bool


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("readiness", help="Check local key configuration without a network request")
    quota = sub.add_parser("quota-status", help="Inspect local quota reservations offline")
    quota.add_argument("--data-dir", type=Path, required=True)
    review = sub.add_parser("review-receipt", help="Inspect aggregate archived coverage offline")
    archive_review = sub.add_parser("review-archive", help="Verify a page of all receipts offline")
    archive_review.add_argument("--data-dir", type=Path, required=True)
    archive_review.add_argument("--before", type=int, help="Continue before this receipt ID")
    archive_review.add_argument("--limit", type=int, default=10)
    page = sub.add_parser("page-inventory", help="List private unverified candidates offline")
    bundle = sub.add_parser("review-history", help="Compare price and action receipts offline")
    overlap = sub.add_parser("review-overlap", help="Compare overlapping dated receipts offline")
    overlap.add_argument("--data-dir", type=Path, required=True)
    overlap.add_argument("--calendar", choices=CALENDARS, required=True)
    overlap.add_argument("--left-receipt", type=int, required=True)
    overlap.add_argument("--right-receipt", type=int, required=True)
    overlap.add_argument(
        "--price-currency", type=Currency, help="Verified raw price currency for checking dividends"
    )
    bundle.add_argument("--data-dir", type=Path, required=True)
    bundle.add_argument("--calendar", choices=CALENDARS, required=True)
    bundle.add_argument(
        "--price-currency", type=Currency, help="Verified currency for gross return comparison"
    )
    bundle.add_argument(
        "--through-receipt",
        type=int,
        help="Screen exact-scope revisions through this existing receipt ID",
    )
    bundle.add_argument(
        "--known-at",
        type=datetime.fromisoformat,
        help="Inclusive timezone-aware receipt cutoff, requires --through-receipt",
    )
    for endpoint in ("price", "dividend", "split"):
        bundle.add_argument(f"--{endpoint}-receipt", type=int, required=True)
    for command in (review, page):
        command.add_argument("--data-dir", type=Path, required=True)
        command.add_argument("--receipt-id", type=int, required=True)
    page.add_argument("--code", help="Match the exact provider code from this exchange receipt")
    page.add_argument("--listing-type")
    page.add_argument("--currency")
    page.add_argument("--offset", type=int, default=0)
    page.add_argument("--limit", type=int, default=50)
    capture = sub.add_parser("inventory", help="Fetch and archive one confirmed inventory")
    capture.add_argument(
        "--diagnose-request",
        action="store_true",
        help="Include the failed provider request stage in diagnostics",
    )
    inspect = sub.add_parser(
        "inspect-inventory", help="Check a local inventory response without acquiring or saving it"
    )
    inspect.add_argument("--response", type=Path, required=True)
    receipts = sub.add_parser(
        "list-inventory-receipts", help="Find saved receipt IDs by inventory scope offline"
    )
    receipts.add_argument("--data-dir", type=Path, required=True)
    receipts.add_argument("--before", type=int, help="Continue before this receipt ID")
    receipts.add_argument("--limit", type=int, default=50)
    for command in (capture, inspect, receipts):
        command.add_argument("--exchange")
        command.add_argument("--inventory", choices=("active", "delisted"))
    plan = sub.add_parser("plan-history", help="Inspect one dated request offline")
    history = sub.add_parser("history", help="Fetch or resume one confirmed dated request")
    batch_plan = sub.add_parser("plan-batch", help="Review a manifest and local progress offline")
    batch_run = sub.add_parser("run-batch", help="Run or resume a reviewed historical manifest")
    batch_review = sub.add_parser("review-batch", help="Verify one page of batch receipts offline")
    for command in (review, batch_review):
        command.add_argument("--calendar", choices=CALENDARS)
    prepare = sub.add_parser("prepare-batch", help="Expand reviewed inventory bindings offline")
    prepare.add_argument("--data-dir", type=Path, required=True)
    prepare.add_argument("--bindings", type=Path, required=True)
    for endpoint in HISTORY_ENDPOINTS:
        prepare.add_argument(f"--{endpoint}-units", type=int, required=True)
    for command in (batch_plan, batch_run, batch_review):
        command.add_argument("--data-dir", type=Path, required=True)
        command.add_argument("--manifest", type=Path, required=True)
    for command in (batch_run, batch_review):
        command.add_argument("--manifest-sha256", required=True)
    batch_review.add_argument("--first-row", type=int, default=1)
    batch_review.add_argument("--limit", type=int, default=MAX_REVIEW_ROWS)
    batch_review.add_argument(
        "--through-receipt", type=int, help="Include only captures through this existing receipt ID"
    )
    batch_review.add_argument(
        "--check-actions", action="store_true", help="Review matching action receipts for prices"
    )
    batch_review.add_argument(
        "--check-revisions",
        action="store_true",
        help="Screen pinned action bundles and overlap pairs for different archived payloads",
    )
    batch_review.add_argument(
        "--check-overlaps",
        action="store_true",
        help="Review each row with the nearest earlier overlapping manifest row",
    )
    batch_review.add_argument(
        "--overlap-prior-before",
        type=int,
        help="Resume earlier overlap checks before this manifest row with --limit 1",
    )
    batch_run.add_argument("--max-requests", type=int, required=True)
    for command in (plan, history):
        command.add_argument("--endpoint", choices=("eod", "div", "splits"), required=True)
        command.add_argument("--symbol", required=True)
        command.add_argument("--listing-id", type=UUID, required=True)
        command.add_argument("--start", type=date.fromisoformat, required=True)
        command.add_argument("--end", type=date.fromisoformat, required=True)
    for command in (capture, history, plan):
        command.add_argument("--data-dir", type=Path, required=True)
        command.add_argument("--cost-units", type=int, required=True)
    for command in (capture, history, batch_run, batch_plan, prepare, quota):
        command.add_argument("--tier", choices=("free", "historian"), required=True)
        command.add_argument("--daily-limit", type=int, required=True)
    for command in (capture, history, batch_run):
        command.add_argument(
            "--confirm",
            action="store_true",
            help="Attest verified scope, identity, entitlement, costs, quota and private retention",
        )
    prepare.add_argument(
        "--confirm",
        action="store_true",
        help="Attest independently verified dated listing bindings and endpoint costs",
    )
    args = _Args()
    parser.parse_args(argv, namespace=args)
    if args.command == "readiness":
        print(json.dumps({"key_configured": key_configured(os.environ.get("EODHD_API_KEY"))}))
        return
    if args.command == "quota-status":
        try:
            report = _quota_report(EodhdArchive(args.data_dir), args.tier, args.daily_limit)
        except EodhdRejected as exc:
            parser.exit(1, f"{exc}\n")
        except (OSError, sqlite3.Error, ValueError):
            parser.exit(1, "local_archive_error\n")
        print(json.dumps(report))
        return
    if args.command == "prepare-batch":
        try:
            output = _prepare_batch(EodhdArchive(args.data_dir), args)
        except EodhdRejected as exc:
            parser.exit(1, f"{exc}\n")
        except (OSError, sqlite3.Error, ValueError):
            parser.exit(1, "local_archive_error\n")
        print(output, end="")
        return
    if args.command in ("review-history", "review-overlap"):
        try:
            assert args.calendar is not None
            archive = EodhdArchive(args.data_dir)
            if args.command == "review-overlap":
                report = review_history_overlap(
                    archive,
                    left_id=args.left_receipt,
                    right_id=args.right_receipt,
                    venue=args.calendar,
                    price_currency=args.price_currency,
                )
            else:
                report = review_history_bundle(
                    archive,
                    price_id=args.price_receipt,
                    dividend_id=args.dividend_receipt,
                    split_id=args.split_receipt,
                    venue=args.calendar,
                    price_currency=args.price_currency,
                    revision_ceiling=args.through_receipt,
                    known_at=args.known_at,
                )
                if args.through_receipt is not None:
                    report["through_receipt"] = args.through_receipt
        except EodhdRejected as exc:
            parser.exit(1, f"{exc}\n")
        except (OSError, sqlite3.Error, ValueError):
            parser.exit(1, "local_archive_error\n")
        print(json.dumps(report))
        return
    if args.command in ("review-archive", "review-receipt", "page-inventory"):
        try:
            archive = EodhdArchive(args.data_dir)
            if args.command == "review-archive":
                report = review_archive(archive, before=args.before, limit=args.limit)
            elif not 1 <= args.receipt_id <= 2**63 - 1:
                raise EodhdRejected("invalid_receipt_id")
            elif args.command == "page-inventory":
                report = inventory_page(
                    archive,
                    args.receipt_id,
                    code=args.code,
                    listing_type=args.listing_type,
                    currency=args.currency,
                    offset=args.offset,
                    limit=args.limit,
                )
            else:
                report = review_receipt(archive, args.receipt_id, args.calendar)
        except EodhdRejected as exc:
            parser.exit(1, f"{exc}\n")
        except (OSError, sqlite3.Error, ValueError):
            parser.exit(1, "local_archive_error\n")
        print(json.dumps(report))
        return
    if args.command in ("plan-batch", "run-batch", "review-batch"):
        try:
            archive = EodhdArchive(args.data_dir)
            if args.command == "review-batch":
                print(json.dumps(_review_batch(archive, args)))
            elif not _batch(archive, args):
                parser.exit(1)
        except EodhdRejected as exc:
            parser.exit(1, f"{exc}\n")
        except (OSError, sqlite3.Error, ValueError):
            parser.exit(1, "local_archive_error\n")
        return
    listing_id: ListingId | None = None
    if args.command in ("history", "plan-history"):
        listing_id = ListingId(args.listing_id)
        request = HistoricalRequest(args.endpoint, args.symbol, args.start, args.end)
    else:
        if (args.exchange is None) != (args.inventory is None):
            parser.error("provide both --exchange and --inventory for an exchange inventory")
        request = (
            HistoricalRequest("exchanges-list")
            if args.exchange is None
            else HistoricalRequest(
                "exchange-symbol-list", args.exchange, delisted=args.inventory == "delisted"
            )
        )
    if args.command == "inspect-inventory":
        try:
            raw = _read_local_file(args.response, MAX_BYTES, "invalid_inventory_file")
            result = parse_response(request, raw, datetime.now(UTC))
        except EodhdRejected as exc:
            parser.exit(1, f"{exc}\n")
        except OSError:
            parser.exit(1, "invalid_inventory_file\n")
        print(json.dumps({"normalized_rows": len(result.observations)}))
        return
    try:
        archive = EodhdArchive(args.data_dir)
        if args.command == "list-inventory-receipts":
            page, next_before = archive.inventory_receipts(
                request, before=args.before, limit=args.limit
            )
            print(json.dumps({"receipts": page, "next_before": next_before}))
            return
        if args.command == "plan-history":
            assert listing_id is not None
            if not 1 <= args.cost_units <= 100_000:
                raise EodhdRejected("invalid_quota_budget")
            _check_history(archive, request, listing_id)
            checkpoint = archive.history_checkpoint(request, listing_id)
            print(
                json.dumps(
                    {
                        "estimated_quota_units": args.cost_units if checkpoint is None else 0,
                        "receipt_id": checkpoint[0] if checkpoint else None,
                        "normalized_rows": checkpoint[1] if checkpoint else None,
                        "minimum_free_bytes": MIN_FREE_BYTES,
                    }
                )
            )
            return
        if not args.confirm:
            raise EodhdRejected("confirmation_required")
        api_key = os.environ.get("EODHD_API_KEY") or ""
        report = _acquire(
            archive,
            request,
            api_key=api_key,
            tier=args.tier,
            units=args.cost_units,
            daily_limit=args.daily_limit,
            confirmed=args.confirm,
            source=Eodhd(api_key),
            listing_id=listing_id,
        )
    except EodhdRejected as exc:
        if args.command == "inventory" and args.diagnose_request and exc.request_stage:
            parser.exit(1, f"{exc.request_stage}:{exc}\n")
        parser.exit(1, f"{exc}\n")
    except (OSError, sqlite3.Error, ValueError):
        parser.exit(1, "local_archive_error\n")
    print(json.dumps(report))


if __name__ == "__main__":
    main()
