# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Offline inspection of private EODHD receipts."""

import json
import sqlite3
from collections import Counter
from dataclasses import asdict, replace
from datetime import date, datetime
from decimal import MAX_EMAX, MIN_EMIN, ROUND_CEILING, ROUND_FLOOR, Context, Decimal
from fractions import Fraction
from hashlib import sha256
from itertools import pairwise
from typing import cast
from uuid import UUID

from quant_platform.data.calendars import expected_sessions, session_closes
from quant_platform.data.eodhd import (
    MAX_ROWS,
    PRICE_CONVENTION,
    PROVIDER,
    DailyPrice,
    Dividend,
    Endpoint,
    EodhdRejected,
    HistoricalRequest,
    HistoricalResponse,
    InventoryListing,
    Split,
    parse_response,
)
from quant_platform.data.eodhd_archive import (
    MAX_RECEIPT_ID,
    NORMALIZATION,
    RIGHTS_SCOPE,
    ArchivedCapture,
    EodhdArchive,
    normalized_json,
)
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.domain.money import Currency

MAX_REVIEWED_ALTERNATIVES = 3
_MIN_ADJUSTMENT_RATIO = Decimal("0.999")
_MAX_ADJUSTMENT_RATIO = Decimal("1.001")


def _decode_request(raw: str) -> HistoricalRequest:
    value: object = json.loads(raw)
    if not isinstance(value, dict):
        raise EodhdRejected("invalid_archive_request")
    fields = cast(dict[str, object], value)
    endpoint = fields.get("endpoint")
    code = fields.get("code")
    start = fields.get("start")
    end = fields.get("end")
    delisted = fields.get("delisted")
    if endpoint == "exchanges-list" and all(item is None for item in (code, start, end, delisted)):
        return HistoricalRequest("exchanges-list")
    if (
        endpoint == "exchange-symbol-list"
        and isinstance(code, str)
        and isinstance(delisted, bool)
        and start is None
        and end is None
    ):
        return HistoricalRequest("exchange-symbol-list", code, delisted=delisted)
    if (
        endpoint in ("eod", "div", "splits")
        and isinstance(code, str)
        and isinstance(start, str)
        and isinstance(end, str)
        and delisted is None
    ):
        return HistoricalRequest(
            cast(Endpoint, endpoint), code, date.fromisoformat(start), date.fromisoformat(end)
        )
    raise EodhdRejected("invalid_archive_request")


def verified_response(
    archive: EodhdArchive,
    receipt_id: int,
    *,
    expected: tuple[HistoricalRequest, ListingId] | None = None,
) -> HistoricalResponse:
    """Reparse a receipt and verify its normalized metadata against the raw evidence."""
    capture = archive.read(receipt_id)
    if capture is None:
        raise EodhdRejected("receipt_not_found")
    return _verify_capture(capture, expected=expected)


def _compare_history_revision(
    selected: HistoricalResponse,
    alternative: HistoricalResponse,
) -> dict[str, int | str]:
    selected_rows = Counter(selected.observations)
    alternative_rows = Counter(alternative.observations)
    added = (selected_rows - alternative_rows).total()
    removed = (alternative_rows - selected_rows).total()
    return {
        "status": "normalized_rows_differ" if added or removed else "normalized_rows_match",
        "rows_added_in_selected": added,
        "rows_removed_in_selected": removed,
    }


def review_history_overlap(
    archive: EodhdArchive,
    *,
    left_id: int,
    right_id: int,
    venue: str,
    price_currency: Currency | None = None,
) -> dict[str, object]:
    """Compare two verified dated captures over their inclusive common window."""
    if left_id == right_id or any(not 1 <= item <= MAX_RECEIPT_ID for item in (left_id, right_id)):
        raise EodhdRejected("invalid_overlap_receipts")
    left = archive.read(left_id)
    right = archive.read(right_id)
    if left is None or right is None:
        raise EodhdRejected("receipt_not_found")
    first = _verify_capture(left)
    second = _verify_capture(right)
    left_request, right_request = first.request, second.request
    if (
        left.listing_id is None
        or left.listing_id != right.listing_id
        or left_request.endpoint != right_request.endpoint
        or left_request.code != right_request.code
        or left_request.start is None
        or left_request.end is None
        or right_request.start is None
        or right_request.end is None
    ):
        raise EodhdRejected("overlap_scope_mismatch")
    try:
        if str(UUID(left.listing_id)) != left.listing_id:
            raise ValueError
    except ValueError:
        raise EodhdRejected("overlap_scope_mismatch") from None
    start = max(left_request.start, right_request.start)
    end = min(left_request.end, right_request.end)
    if start > end:
        raise EodhdRejected("no_history_overlap")
    sessions = _calendar_sessions(venue, start, end)
    report: dict[str, object] = {
        "method": "eodhd_history_overlap_v2",
        "receipt_ids": [left_id, right_id],
        "body_sha256": [left.digest, right.digest],
        "received_at": [first.received_at.isoformat(), second.received_at.isoformat()],
        "endpoint": left_request.endpoint,
        "calendar": venue,
        "overlap_start": start.isoformat(),
        "overlap_end": end.isoformat(),
        "expected_sessions": len(sessions),
        "research_eligibility": "requires_independent_review",
    }
    if left_request.endpoint == "eod":
        first_prices = {
            row.day: row
            for row in first.observations
            if isinstance(row, DailyPrice) and start <= row.day <= end
        }
        second_prices = {
            row.day: row
            for row in second.observations
            if isinstance(row, DailyPrice) and start <= row.day <= end
        }
        premature = (
            _premature_session_days(venue, first.received_at, sessions & first_prices.keys()),
            _premature_session_days(venue, second.received_at, sessions & second_prices.keys()),
        )
        report.update(_compare_overlap_prices(sessions, first_prices, second_prices, premature))
    else:
        report.update(
            _compare_overlap_actions(first, second, start, end, sessions, venue, price_currency)
        )
    return report


def _overlap_actions(
    response: HistoricalResponse, start: date, end: date
) -> Counter[Dividend | Split]:
    counts: Counter[Dividend | Split] = Counter()
    for row in response.observations:
        if isinstance(row, (Dividend, Split)) and start <= _action_day(row) <= end:
            counts[row] += 1
    return counts


def _compare_overlap_actions(
    first: HistoricalResponse,
    second: HistoricalResponse,
    start: date,
    end: date,
    sessions: set[date],
    venue: str,
    price_currency: Currency | None,
) -> dict[str, object]:
    left, right = _overlap_actions(first, start, end), _overlap_actions(second, start, end)
    outside_sessions = [
        sum(count for row, count in rows.items() if _action_day(row) not in sessions)
        for rows in (left, right)
    ]
    premature = [
        _received_before_final_close(venue, response.received_at, sessions)
        for response in (first, second)
    ]
    if not sessions:
        status = "no_overlap_sessions"
    elif any(premature):
        status = "action_receipt_before_overlap_close"
    elif any(outside_sessions):
        status = "action_outside_sessions"
    else:
        status = "observed_rows_comparable"
    left_only = (left - right).total()
    right_only = (right - left).total()
    dividend_issue = None
    if status != "observed_rows_comparable":
        verdict = "incomplete_coverage"
    elif left_only or right_only:
        verdict = "observations_differ"
    elif len({_action_day(row) for row in left}) != left.total():
        verdict = "ambiguous_actions"
    else:
        dividend_issue = _dividend_input_issue(
            [row for row in left if isinstance(row, Dividend)], price_currency
        )
        verdict = "unsupported_actions" if dividend_issue else "observations_match"
    return {
        "overlap_verdict": verdict,
        "action_comparison_status": status,
        "premature_action_receipts": premature,
        "action_rows_outside_sessions": outside_sessions,
        "left_only_action_rows": left_only,
        "right_only_action_rows": right_only,
        "action_rows": [left.total(), right.total()],
        **({"dividend_input_issue": dividend_issue} if dividend_issue else {}),
    }


def _action_day(row: Dividend | Split) -> date:
    return row.ex_date if isinstance(row, Dividend) else row.day


def _dividend_input_issue(dividends: list[Dividend], price_currency: Currency | None) -> str | None:
    if price_currency is not None and any(row.currency != price_currency.code for row in dividends):
        return "dividend_currency_mismatch"
    if any(row.unadjusted_value is None for row in dividends):
        return "missing_unadjusted_dividend"
    if any(row.unadjusted_value is not None and row.unadjusted_value <= 0 for row in dividends):
        return "nonpositive_unadjusted_dividend"
    if any(row.currency is None for row in dividends):
        return "missing_dividend_currency"
    return None


def _compare_overlap_prices(
    sessions: set[date],
    left: dict[date, DailyPrice],
    right: dict[date, DailyPrice],
    premature: tuple[set[date], set[date]],
) -> dict[str, object]:
    common = (sessions & left.keys() & right.keys()) - premature[0] - premature[1]
    different_ohlcv = sum(
        replace(left[day], adjusted_close=right[day].adjusted_close) != right[day] for day in common
    )
    compared = different = 0
    for previous, current in pairwise(sorted(sessions)):
        if previous in common and current in common:
            compared += 1
            different += Fraction(left[current].adjusted_close) * Fraction(
                right[previous].adjusted_close
            ) != Fraction(right[current].adjusted_close) * Fraction(left[previous].adjusted_close)
    missing = [len(sessions - prices.keys()) for prices in (left, right)]
    unexpected = [len(prices.keys() - sessions) for prices in (left, right)]
    if different_ohlcv or different:
        verdict = "observations_differ"
    elif not sessions or any(missing) or any(unexpected) or any(premature):
        verdict = "incomplete_coverage"
    elif not compared:
        verdict = "no_return_intervals"
    else:
        verdict = "observations_match"
    return {
        "overlap_verdict": verdict,
        "missing_price_sessions": missing,
        "unexpected_price_dates": unexpected,
        "premature_price_sessions": [len(days) for days in premature],
        "compared_ohlcv_rows": len(common),
        "different_ohlcv_rows": different_ohlcv,
        "compared_adjusted_intervals": compared,
        "different_adjusted_intervals": different,
    }


def review_archive(
    archive: EodhdArchive, *, before: int | None, limit: int
) -> dict[str, int | None]:
    """Verify a cursor page, including inventory and superseded revisions."""
    ids = archive.receipt_ids(before=before, limit=limit)
    page = ids[:limit]
    for receipt_id in page:
        try:
            if receipt_id <= 0:
                raise EodhdRejected("invalid_receipt_id")
            verified_response(archive, receipt_id)
        except EodhdRejected as exc:
            raise EodhdRejected(f"receipt_{receipt_id}_{exc}") from None
        except (OSError, sqlite3.Error, ValueError, TypeError, RecursionError):
            raise EodhdRejected(f"receipt_{receipt_id}_review_failed") from None
    return {
        "verified_receipts": len(page),
        "first_receipt": page[0] if page else None,
        "last_receipt": page[-1] if page else None,
        "next_before": page[-1] if len(ids) > limit else None,
    }


def _verify_capture(
    capture: ArchivedCapture, *, expected: tuple[HistoricalRequest, ListingId] | None = None
) -> HistoricalResponse:
    if capture.provider != PROVIDER or capture.normalization != NORMALIZATION:
        raise EodhdRejected("unsupported_archive_receipt")
    request = _decode_request(capture.request)
    if expected is not None and (request, capture.listing_id) != (expected[0], str(expected[1])):
        raise EodhdRejected("archive_checkpoint_mismatch")
    response = parse_response(request, capture.payload, capture.received_at)
    if (
        capture.rights_scope != RIGHTS_SCOPE
        or capture.tier not in ("free", "historian")
        or capture.rights_verified_at.utcoffset() is None
        or capture.rights_verified_at > response.received_at
    ):
        raise EodhdRejected("invalid_archive_rights")
    convention = PRICE_CONVENTION if request.endpoint == "eod" else None
    if (
        capture.row_count != len(response.observations)
        or capture.convention != convention
        or capture.observations != normalized_json(response)
        or (request.start is None) != (capture.listing_id is None)
    ):
        raise EodhdRejected("archive_metadata_mismatch")
    return response


def review_history_bundle(
    archive: EodhdArchive,
    *,
    price_id: int,
    dividend_id: int,
    split_id: int,
    venue: str,
    price_currency: Currency | None = None,
    alternative_ids: dict[str, int] | None = None,
    revision_ceiling: int | None = None,
    known_at: datetime | None = None,
) -> dict[str, object]:
    """Review exact, matching price and action receipts without promoting their observations."""
    ids = (price_id, dividend_id, split_id)
    if len(set(ids)) != 3 or any(not 1 <= item <= MAX_RECEIPT_ID for item in ids):
        raise EodhdRejected("invalid_history_bundle_receipts")
    if revision_ceiling is not None and (
        max(ids) > revision_ceiling or not archive.has_receipt(revision_ceiling)
    ):
        raise EodhdRejected("invalid_history_revision_ceiling")
    if known_at is not None:
        if revision_ceiling is None:
            raise EodhdRejected("history_cutoff_requires_receipt_ceiling")
        try:
            known_at = utc_timestamp(known_at)
        except (ValueError, OverflowError):
            raise EodhdRejected("invalid_history_cutoff") from None
    captures: list[ArchivedCapture] = []
    responses: list[HistoricalResponse] = []
    for receipt_id, endpoint in zip(ids, ("eod", "div", "splits"), strict=True):
        capture = archive.read(receipt_id)
        if capture is None:
            raise EodhdRejected("receipt_not_found")
        response = _verify_capture(capture)
        if response.request.endpoint != endpoint:
            raise EodhdRejected("history_bundle_endpoint_mismatch")
        if known_at is not None and response.received_at > known_at:
            raise EodhdRejected("history_bundle_received_after_cutoff")
        captures.append(capture)
        responses.append(response)

    price, dividends, splits = responses
    request = price.request
    listing = captures[0].listing_id
    if (
        listing is None
        or request.start is None
        or request.end is None
        or any(capture.listing_id != listing for capture in captures)
        or any(
            (item.request.code, item.request.start, item.request.end)
            != (request.code, request.start, request.end)
            for item in (dividends, splits)
        )
    ):
        raise EodhdRejected("history_bundle_scope_mismatch")
    try:
        listing_id = ListingId(UUID(listing))
        if str(listing_id) != listing:
            raise ValueError
    except ValueError:
        raise EodhdRejected("history_bundle_scope_mismatch") from None

    sessions = _price_sessions(request, venue)
    price_rows = {row.day: row for row in price.observations if isinstance(row, DailyPrice)}
    dividend_rows = [row for row in dividends.observations if isinstance(row, Dividend)]
    split_rows = [row for row in splits.observations if isinstance(row, Split)]
    price_days = set(price_rows)
    premature = _premature_session_days(venue, price.received_at, sessions & price_days)
    premature_action_endpoints = [
        response.request.endpoint
        for response in (dividends, splits)
        if _received_before_final_close(venue, response.received_at, sessions)
    ]
    dividend_days = {row.ex_date for row in dividend_rows}
    split_days = {row.day for row in split_rows}
    receipts = [
        {
            "receipt_id": receipt_id,
            "endpoint": item.request.endpoint,
            "received_at": item.received_at.isoformat(),
            "normalized_rows": len(item.observations),
        }
        for receipt_id, item in zip(ids, responses, strict=True)
    ]
    fingerprint = [
        "eodhd-history-bundle-v1",
        venue,
        ids,
        [
            [
                capture.provider,
                capture.request,
                capture.received_at.isoformat(),
                capture.listing_id,
                capture.digest,
                capture.normalization,
                capture.convention,
                capture.rights_scope,
                capture.tier,
                capture.rights_verified_at.isoformat(),
            ]
            for capture in captures
        ],
    ]
    bundle_sha256 = sha256(json.dumps(fingerprint, separators=(",", ":")).encode()).hexdigest()
    report: dict[str, object] = {
        "bundle_sha256": bundle_sha256,
        "calendar": venue,
        "receipts": receipts,
        "expected_sessions": len(sessions),
        "missing_price_sessions": len(sessions - price_days),
        "unexpected_price_dates": len(price_days - sessions),
        "premature_price_sessions": len(premature),
        "premature_action_endpoints": premature_action_endpoints,
        "dividend_dates_outside_sessions": len(dividend_days - sessions),
        "dividend_sessions_without_price": len((dividend_days & sessions) - price_days),
        "split_dates_outside_sessions": len(split_days - sessions),
        "split_sessions_without_price": len((split_days & sessions) - price_days),
        "research_eligibility": "requires_independent_review",
    }
    if known_at is not None:
        report["known_at"] = known_at.isoformat()
    if revision_ceiling is not None:
        revision_report = _review_bundle_revisions(
            archive,
            listing_id,
            ids,
            responses,
            through_receipt=revision_ceiling,
            known_at=known_at,
        )
        report.update(revision_report)
    elif alternative_ids:
        comparisons: dict[str, dict[str, int | str]] = {}
        for selected in responses:
            endpoint = selected.request.endpoint
            alternative_id = alternative_ids.get(endpoint)
            if alternative_id is not None:
                alternative = verified_response(
                    archive, alternative_id, expected=(selected.request, listing_id)
                )
                comparisons[endpoint] = _compare_history_revision(selected, alternative)
        report["revision_comparisons"] = comparisons
    if "revision_comparisons" in report:
        report["bundle_consistency"] = "revision_quarantined"
    elif price_currency is None:
        report["bundle_consistency"] = "price_currency_required"
    else:
        adjustment = _adjustment_check(
            sessions,
            price_rows,
            dividend_rows,
            split_rows,
            price_currency,
            has_premature_prices=bool(premature),
            has_premature_actions=bool(premature_action_endpoints),
        )
        report["adjustment_check"] = adjustment
        verdicts = (
            adjustment["status"],
            adjustment["path_status"],
            adjustment["window_status"],
            adjustment["subwindow_status"],
        )
        if "adjustment_mismatch" in verdicts:
            report["bundle_consistency"] = "adjustment_mismatch"
        elif "indeterminate" in verdicts:
            report["bundle_consistency"] = "indeterminate"
        elif all(verdict == "matched" for verdict in verdicts):
            report["bundle_consistency"] = "observations_match"
        else:
            report["bundle_consistency"] = "comparison_blocked"
    return report


def _review_bundle_revisions(
    archive: EodhdArchive,
    listing_id: ListingId,
    selected_ids: tuple[int, int, int],
    responses: list[HistoricalResponse],
    *,
    through_receipt: int,
    known_at: datetime | None,
) -> dict[str, object]:
    primary_ids: dict[str, int] = {}
    primary_comparisons: dict[str, dict[str, int | str]] = {}
    additional_comparisons: dict[str, list[dict[str, int | str]]] = {}
    truncated_endpoints: list[str] = []
    for selected_id, selected in zip(selected_ids, responses, strict=True):
        endpoint = selected.request.endpoint
        candidates = archive.differing_history_receipts(
            selected_id,
            through_receipt=through_receipt,
            limit=MAX_REVIEWED_ALTERNATIVES + 1,
            known_at=known_at,
        )
        if not candidates:
            continue
        if len(candidates) > MAX_REVIEWED_ALTERNATIVES:
            truncated_endpoints.append(endpoint)
        primary_ids[endpoint] = candidates[0]
        for candidate_id in candidates[:MAX_REVIEWED_ALTERNATIVES]:
            candidate = verified_response(
                archive, candidate_id, expected=(selected.request, listing_id)
            )
            comparison = _compare_history_revision(selected, candidate)
            if candidate_id == candidates[0]:
                primary_comparisons[endpoint] = comparison
            else:
                additional_comparisons.setdefault(endpoint, []).append(
                    {"receipt_id": candidate_id, **comparison}
                )
    report: dict[str, object] = {
        "revision_check": {
            "status": "different_payloads" if primary_ids else "no_differing_payload_found",
            "alternative_receipt_ids": primary_ids,
        }
    }
    if primary_comparisons:
        report["revision_comparisons"] = primary_comparisons
    if additional_comparisons:
        report["additional_revision_comparisons"] = additional_comparisons
    if truncated_endpoints:
        report["revision_search_truncated_endpoints"] = truncated_endpoints
    return report


def _bounded_ratio_status(lower: Decimal, upper: Decimal) -> str:
    if upper < _MIN_ADJUSTMENT_RATIO or lower > _MAX_ADJUSTMENT_RATIO:
        return "adjustment_mismatch"
    if _MIN_ADJUSTMENT_RATIO <= lower <= upper <= _MAX_ADJUSTMENT_RATIO:
        return "matched"
    return "indeterminate"


def _combined_ratio_status(statuses: set[str]) -> str:
    if "adjustment_mismatch" in statuses:
        return "adjustment_mismatch"
    if "indeterminate" in statuses:
        return "indeterminate"
    return "matched"


def _adjustment_check(
    sessions: set[date],
    prices: dict[date, DailyPrice],
    dividends: list[Dividend],
    splits: list[Split],
    price_currency: Currency,
    *,
    has_premature_prices: bool,
    has_premature_actions: bool,
) -> dict[str, object]:
    dividend_by_day = {row.ex_date: row for row in dividends}
    split_by_day = {row.day: row for row in splits}
    status = "matched"
    window_status = "not_compared"
    path_status = "not_compared"
    subwindow_status = "not_compared"
    compared = mismatched = 0
    if prices.keys() != sessions:
        status = "price_session_mismatch"
    elif has_premature_prices:
        status = "price_received_before_close"
    elif len(sessions) < 2:
        status = "insufficient_sessions"
    elif has_premature_actions:
        status = "action_receipt_before_window_close"
    elif (dividend_by_day.keys() | split_by_day.keys()) - sessions:
        status = "action_outside_sessions"
    elif len(dividend_by_day) != len(dividends) or len(split_by_day) != len(splits):
        status = "ambiguous_action_rows"
    elif dividend_by_day.keys() & split_by_day.keys():
        status = "split_and_dividend_same_session"
    elif (dividend_issue := _dividend_input_issue(dividends, price_currency)) is not None:
        status = dividend_issue
    else:
        tolerance = Fraction(1, 1000)
        # Bound rounding error without growing an exact rational across the full window.
        lower_context = Context(prec=50, rounding=ROUND_FLOOR, Emin=MIN_EMIN, Emax=MAX_EMAX)
        upper_context = Context(prec=50, rounding=ROUND_CEILING, Emin=MIN_EMIN, Emax=MAX_EMAX)
        lower = upper = Decimal(1)
        min_lower = min_upper = max_lower = max_upper = Decimal(1)
        checkpoint_statuses: set[str] = set()
        subwindow_statuses: set[str] = set()
        for previous, current in pairwise(prices[day] for day in sorted(sessions)):
            dividend = dividend_by_day.get(current.day)
            split = split_by_day.get(current.day)
            unadjusted = dividend.unadjusted_value if dividend is not None else None
            cash = Fraction(unadjusted) if unadjusted is not None else 0
            shares = Fraction(split.new_shares) / Fraction(split.old_shares) if split else 1
            reconstructed = (shares * Fraction(current.close) + cash) / Fraction(previous.close)
            adjusted = Fraction(current.adjusted_close) / Fraction(previous.adjusted_close)
            compared += 1
            if abs(reconstructed - adjusted) > tolerance:
                mismatched += 1
            relative = reconstructed / adjusted
            numerator = Decimal(relative.numerator)
            denominator = Decimal(relative.denominator)
            lower = lower_context.multiply(lower, lower_context.divide(numerator, denominator))
            upper = upper_context.multiply(upper, upper_context.divide(numerator, denominator))
            window_status = _bounded_ratio_status(lower, upper)
            checkpoint_statuses.add(window_status)
            # A subwindow ratio divides this prefix by an earlier prefix.
            # The largest and smallest earlier products bound the two extremes.
            for prior_lower, prior_upper in ((min_lower, min_upper), (max_lower, max_upper)):
                subwindow_statuses.add(
                    _bounded_ratio_status(
                        lower_context.divide(lower, prior_upper),
                        upper_context.divide(upper, prior_lower),
                    )
                )
            min_lower, min_upper = min(min_lower, lower), min(min_upper, upper)
            max_lower, max_upper = max(max_lower, lower), max(max_upper, upper)
        if mismatched:
            status = "adjustment_mismatch"
        path_status = _combined_ratio_status(checkpoint_statuses)
        subwindow_status = _combined_ratio_status(subwindow_statuses)
    return {
        "method": "gross_ex_date_close_v2",
        "price_currency": price_currency.code,
        "tolerance_basis_points": 10,
        "status": status,
        "compared_intervals": compared,
        "mismatched_intervals": mismatched,
        "window_status": window_status,
        "path_status": path_status,
        "subwindow_status": subwindow_status,
    }


def inventory_page(
    archive: EodhdArchive,
    receipt_id: int,
    *,
    listing_type: str | None,
    currency: str | None,
    offset: int,
    limit: int,
    code: str | None = None,
) -> dict[str, object]:
    """Return a bounded page of unverified provider candidates in receipt order."""
    if not 0 <= offset <= MAX_ROWS or not 1 <= limit <= 200:
        raise EodhdRejected("invalid_inventory_page")
    response = verified_response(archive, receipt_id)
    if response.request.endpoint != "exchange-symbol-list":
        raise EodhdRejected("symbol_inventory_receipt_required")
    matches = [
        row
        for row in response.observations
        if isinstance(row, InventoryListing)
        and (code is None or row.code == code)
        and (listing_type is None or row.instrument_type == listing_type)
        and (currency is None or row.currency == currency)
    ]
    return {
        "receipt_id": receipt_id,
        "inventory_delisted": response.request.delisted,
        "identity_status": "unverified_provider_candidates",
        "matched_rows": len(matches),
        "offset": offset,
        "next_offset": offset + limit if offset + limit < len(matches) else None,
        "rows": [asdict(row) for row in matches[offset : offset + limit]],
    }


def review_receipt(
    archive: EodhdArchive, receipt_id: int, venue: str | None = None
) -> dict[str, object]:
    """Check preserved evidence and summarize coverage without printing source records."""
    response = verified_response(archive, receipt_id)
    request = response.request
    days: set[date] = set()
    for observation in response.observations:
        if isinstance(observation, Dividend):
            days.add(observation.ex_date)
        elif isinstance(observation, (DailyPrice, Split)):
            days.add(observation.day)
    report: dict[str, object] = {
        "receipt_id": receipt_id,
        "endpoint": request.endpoint,
        "inventory_delisted": request.delisted,
        "received_at": response.received_at.isoformat(),
        "normalized_rows": len(response.observations),
        "distinct_observed_dates": len(days),
        "research_eligibility": "requires_independent_review",
    }
    if venue is not None:
        expected, missing, unexpected, premature = price_session_counts(response, venue)
        report.update(
            calendar=venue,
            expected_sessions=expected,
            missing_sessions=missing,
            unexpected_dates=unexpected,
            premature_price_sessions=premature,
        )
    return report


def price_session_counts(response: HistoricalResponse, venue: str) -> tuple[int, int, int, int]:
    """Count expected, missing, unexpected and premature sessions in a price receipt."""
    expected = _price_sessions(response.request, venue)
    observed = {row.day for row in response.observations if isinstance(row, DailyPrice)}
    premature = _premature_session_days(venue, response.received_at, expected & observed)
    return len(expected), len(expected - observed), len(observed - expected), len(premature)


def _received_before_final_close(venue: str, received_at: datetime, sessions: set[date]) -> bool:
    if not sessions:
        return False
    last_session = max(sessions)
    return received_at.date() < last_session or bool(
        _premature_session_days(venue, received_at, {last_session})
    )


def _premature_session_days(venue: str, received_at: datetime, observed: set[date]) -> set[date]:
    # XNYS and XTSE close on the UTC session date. Callers handle any later labels.
    day = received_at.date()
    if day not in observed:
        return set()
    try:
        return {label for label, close in session_closes(venue, day, day) if received_at < close}
    except (ValueError, OverflowError):
        raise EodhdRejected("calendar_range_unavailable") from None


def _price_sessions(request: HistoricalRequest, venue: str) -> set[date]:
    if request.endpoint != "eod" or request.start is None or request.end is None:
        raise EodhdRejected("price_receipt_required_for_calendar")
    return _calendar_sessions(venue, request.start, request.end)


def _calendar_sessions(venue: str, start: date, end: date) -> set[date]:
    try:
        return set(expected_sessions(venue, start, end))
    except (ValueError, OverflowError):
        raise EodhdRejected("calendar_range_unavailable") from None
