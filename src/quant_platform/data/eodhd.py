# free signals: https://194-242-56-10.sslip.io/m/gh
"""Bounded EODHD historical transport and retrospective observation parsing."""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from typing import Literal, cast
from urllib.parse import urlencode

from quant_platform.data.imports import ImportRejected

PROVIDER = "eodhd"
HOST = "eodhd.com"
MAX_BYTES = 8_000_000
MAX_ACCOUNT_BYTES = 64 * 1024
MAX_ROWS = 50_000
PRICE_CONVENTION = "eodhd:daily:raw-ohlc:split-adjusted-volume:provider-adjusted-close"
Endpoint = Literal["eod", "div", "splits", "exchanges-list", "exchange-symbol-list"]

_CODE = re.compile(r"[A-Z0-9][A-Z0-9_-]{0,19}")
_SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9_-]{0,39}\.[A-Z0-9][A-Z0-9_-]{0,19}")
_CURRENCY = re.compile(r"[A-Z]{3}")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SPLIT = re.compile(r"([0-9]{1,12}(?:\.[0-9]{1,8})?)/([0-9]{1,12}(?:\.[0-9]{1,8})?)")


class EodhdRejected(ImportRejected):
    """Credential-safe provider rejection with a bounded diagnostic code."""

    def __init__(self, code: str, *, retry_at: datetime | None = None) -> None:
        super().__init__(code)
        self.retry_at = retry_at
        self.request_stage: Literal["account_meter", "data_request"] | None = None


@dataclass(frozen=True, slots=True)
class HistoricalRequest:
    endpoint: Endpoint
    code: str | None = None
    start: date | None = None
    end: date | None = None
    delisted: bool | None = None

    def target(self) -> tuple[str, dict[str, str]]:
        """Build only supported paths and non-secret parameters."""
        if self.endpoint == "exchanges-list":
            if any(v is not None for v in (self.code, self.start, self.end, self.delisted)):
                raise EodhdRejected("invalid_request")
            return "/api/exchanges-list/", {"fmt": "json"}
        if self.endpoint == "exchange-symbol-list":
            if (
                self.code is None
                or not _CODE.fullmatch(self.code)
                or self.delisted is None
                or self.start is not None
                or self.end is not None
            ):
                raise EodhdRejected("invalid_request")
            return f"/api/exchange-symbol-list/{self.code}", {
                "fmt": "json",
                "delisted": "1" if self.delisted else "0",
            }
        if (
            self.endpoint not in ("eod", "div", "splits")
            or self.code is None
            or not _SYMBOL.fullmatch(self.code)
            or self.start is None
            or self.end is None
            or self.start > self.end
            or self.delisted is not None
        ):
            raise EodhdRejected("invalid_request")
        return f"/api/{self.endpoint}/{self.code}", {
            "fmt": "json",
            "from": self.start.isoformat(),
            "to": self.end.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class DailyPrice:
    day: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    adjusted_close: Decimal
    split_adjusted_volume: int


@dataclass(frozen=True, slots=True)
class Dividend:
    ex_date: date
    adjusted_value: Decimal
    unadjusted_value: Decimal | None
    currency: str | None
    declaration_date: date | None
    record_date: date | None
    payment_date: date | None


@dataclass(frozen=True, slots=True)
class Split:
    day: date
    new_shares: Decimal
    old_shares: Decimal


@dataclass(frozen=True, slots=True)
class Exchange:
    code: str
    name: str
    mic_text: str | None
    country: str
    currency: str | None


@dataclass(frozen=True, slots=True)
class InventoryListing:
    code: str
    name: str
    exchange_text: str
    currency: str | None
    instrument_type: str
    isin: str | None


Observation = DailyPrice | Dividend | Split | Exchange | InventoryListing


@dataclass(frozen=True, slots=True)
class HistoricalResponse:
    request: HistoricalRequest
    received_at: datetime
    payload: bytes = field(repr=False)
    observations: tuple[Observation, ...]


def _invalid() -> EodhdRejected:
    return EodhdRejected("invalid_response")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for key, value in pairs:
        if key in fields:
            raise _invalid()
        fields[key] = value
    return fields


def _reject_constant(_: str) -> object:
    raise _invalid()


def _contains_decoded_key(items: list[object], archive_key: str) -> bool:
    # Inspect decoded strings, including escaped keys and ignored extension fields.
    stack: list[Iterator[object]] = [iter(items)]
    exhausted = object()
    while stack:
        item = next(stack[-1], exhausted)
        if item is exhausted:
            stack.pop()
        elif isinstance(item, str) and archive_key in item:
            return True
        elif isinstance(item, list):
            stack.append(iter(cast(list[object], item)))
        elif isinstance(item, dict):
            fields = cast(dict[str, object], item)
            if any(archive_key in name for name in fields):
                return True
            stack.append(iter(fields.values()))
    return False


def _string(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 512
        or not value.isprintable()
        or value != value.strip()
    ):
        raise _invalid()
    return value


def _optional_string(value: object) -> str | None:
    return None if value is None or value == "" else _string(value)


def _currency(value: object) -> str | None:
    currency = _optional_string(value)
    if currency is not None and not _CURRENCY.fullmatch(currency):
        raise _invalid()
    return currency


def _date(value: object) -> date:
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        raise _invalid()
    return date.fromisoformat(value)


def _optional_date(value: object) -> date | None:
    return None if value is None or value == "" else _date(value)


def _number(value: object, *, signed: bool = False) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise _invalid()
    amount = Decimal(value)
    minimum = Decimal("-1e18") if signed else Decimal(0)
    if not amount.is_finite() or not minimum <= amount <= Decimal("1e18"):
        raise _invalid()
    exponent = amount.as_tuple().exponent
    if not isinstance(exponent, int) or not -24 <= exponent <= 18:
        raise _invalid()
    return amount


def _dated_observation(
    endpoint: Endpoint, row: dict[str, object], day: date
) -> DailyPrice | Dividend | Split:
    if endpoint == "eod":
        opening = _number(row.get("open"))
        high = _number(row.get("high"))
        low = _number(row.get("low"))
        close = _number(row.get("close"))
        adjusted_close = _number(row.get("adjusted_close"))
        volume = row.get("volume")
        if (
            low <= 0
            or adjusted_close <= 0
            or not low <= min(opening, close) <= max(opening, close) <= high
            or not isinstance(volume, int)
            or isinstance(volume, bool)
            or not 0 <= volume <= 2**63 - 1
        ):
            raise _invalid()
        return DailyPrice(day, opening, high, low, close, adjusted_close, volume)
    if endpoint == "splits":
        ratio = _SPLIT.fullmatch(_string(row.get("split")))
        if ratio is None:
            raise _invalid()
        new, old = Decimal(ratio[1]), Decimal(ratio[2])
        if new <= 0 or old <= 0 or new == old:
            raise _invalid()
        return Split(day, new, old)
    unadjusted = row.get("unadjustedValue")
    return Dividend(
        day,
        _number(row.get("value")),
        None if unadjusted is None else _number(unadjusted, signed=True),
        _currency(row.get("currency")),
        _optional_date(row.get("declarationDate")),
        _optional_date(row.get("recordDate")),
        _optional_date(row.get("paymentDate")),
    )


def _inventory_text(
    row: dict[str, object],
    field_name: Literal["Code", "Name", "Exchange", "Type", "Country"],
) -> str:
    try:
        return _string(row.get(field_name))
    except EodhdRejected:
        raise EodhdRejected(f"invalid_inventory_{field_name.lower()}") from None


def _inventory_observation(
    endpoint: Endpoint, row: dict[str, object]
) -> Exchange | InventoryListing:
    code = _inventory_text(row, "Code")
    name = _inventory_text(row, "Name")
    try:
        currency = _currency(row.get("Currency"))
    except EodhdRejected:
        raise EodhdRejected("invalid_inventory_currency") from None
    optional_field = "OperatingMIC" if endpoint == "exchanges-list" else "Isin"
    try:
        optional_identifier = _optional_string(row.get(optional_field))
    except EodhdRejected:
        raise EodhdRejected(f"invalid_inventory_{optional_field.lower()}") from None
    if endpoint == "exchanges-list":
        if not _CODE.fullmatch(code):
            raise EodhdRejected("invalid_inventory_code")
        return Exchange(
            code,
            name,
            optional_identifier,
            _inventory_text(row, "Country"),
            currency,
        )
    return InventoryListing(
        code,
        name,
        _inventory_text(row, "Exchange"),
        currency,
        _inventory_text(row, "Type"),
        optional_identifier,
    )


def parse_response(
    request: HistoricalRequest,
    payload: bytes,
    received_at: datetime,
    *,
    archive_key: str | None = None,
) -> HistoricalResponse:
    """Validate an entire response without inventing missing rows or availability."""
    path, _ = request.target()
    if len(payload) > MAX_BYTES:
        raise EodhdRejected("response_too_large")
    if archive_key is not None:
        if not key_configured(archive_key):
            raise EodhdRejected("credential_not_configured")
        if archive_key.encode("ascii") in payload or archive_key in path:
            raise EodhdRejected("credential_in_archive_input")
    if received_at.utcoffset() is None:
        raise EodhdRejected("invalid_receipt_time")
    received_at = received_at.astimezone(UTC)
    inventory = request.endpoint in ("exchanges-list", "exchange-symbol-list")
    try:
        decoded: object = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_float=Decimal,
        )
    except (EodhdRejected, ValueError, RecursionError, InvalidOperation):
        raise (EodhdRejected("invalid_inventory_json") if inventory else _invalid()) from None
    try:
        if not isinstance(decoded, list):
            raise EodhdRejected("invalid_inventory_envelope") if inventory else _invalid()
        items = cast(list[object], decoded)
        if len(items) > MAX_ROWS:
            raise EodhdRejected("inventory_row_limit") if inventory else _invalid()
        if archive_key is not None and _contains_decoded_key(items, archive_key):
            raise EodhdRejected("credential_in_archive_input")
        rows: list[Observation] = []
        seen_days: set[date] = set()
        for item in items:
            if not isinstance(item, dict):
                raise EodhdRejected("invalid_inventory_row") if inventory else _invalid()
            row = cast(dict[str, object], item)
            if request.start is None or request.end is None:
                rows.append(_inventory_observation(request.endpoint, row))
                continue
            day = _date(row.get("date"))
            if not request.start <= day <= request.end or day > received_at.date():
                raise _invalid()
            if request.endpoint == "eod" and day in seen_days:
                raise _invalid()
            seen_days.add(day)
            rows.append(_dated_observation(request.endpoint, row, day))
    except EodhdRejected:
        raise
    except (ValueError, RecursionError, InvalidOperation):
        raise _invalid() from None
    return HistoricalResponse(request, received_at, payload, tuple(rows))


def key_configured(api_key: str | None) -> bool:
    """Report local credential readiness without disclosing it or inferring entitlement."""
    return bool(api_key and re.fullmatch(r"[A-Za-z0-9._-]{1,256}", api_key))


def _status_error(status: int) -> EodhdRejected:
    if status in (401, 402, 403):
        return EodhdRejected("access_denied")
    if status == 429:
        return EodhdRejected("rate_limited")
    if 300 <= status < 400:
        return EodhdRejected("redirect_blocked")
    if status == 404:
        return EodhdRejected("resource_unavailable")
    return EodhdRejected("http_error")


def _check_body_headers(response: HTTPResponse, max_bytes: int) -> None:
    if response.headers.defects:
        raise EodhdRejected("invalid_response_framing")
    headers = [(name.lower(), value.strip(" \t").lower()) for name, value in response.getheaders()]
    lengths = [value for name, value in headers if name == "content-length"]
    transfers = [value for name, value in headers if name == "transfer-encoding"]
    encodings = [value for name, value in headers if name == "content-encoding"]
    if transfers and (transfers != ["chunked"] or not response.chunked or lengths):
        raise EodhdRejected("invalid_response_framing")
    if lengths and (
        len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]) or response.length is None
    ):
        raise EodhdRejected("invalid_response_framing")
    if encodings and encodings != ["identity"]:
        raise EodhdRejected("unsupported_content_encoding")
    if response.length is not None and response.length > max_bytes:
        raise EodhdRejected("response_too_large")


def _retry_deadline(value: str | None, now: datetime) -> datetime | None:
    if value is None or len(value) > 80:
        return None
    try:
        if re.fullmatch(r"[0-9]{1,12}", value):
            return now + timedelta(seconds=int(value))
        parsed = parsedate_to_datetime(value)
        if parsed.utcoffset() is not None:
            return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    return None


def _account_headroom(payload: bytes) -> int:
    try:
        decoded: object = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        if isinstance(decoded, dict):
            fields = cast(dict[str, object], decoded)
            used = fields.get("apiRequests")
            limit = fields.get("dailyRateLimit")
            if (
                type(used) is int
                and type(limit) is int
                and 0 <= used <= 2**31 - 1
                and 1 <= limit <= 2**31 - 1
            ):
                return max(0, limit - used)
    except (ValueError, RecursionError):
        pass
    raise EodhdRejected("invalid_account_meter") from None


class Eodhd:
    """Low-level adapter. Callers own approval, entitlement and quota reservations."""

    name = PROVIDER

    def __init__(self, api_key: str) -> None:
        if not key_configured(api_key):
            raise EodhdRejected("credential_not_configured")
        self._api_key = api_key

    def fetch(self, request: HistoricalRequest) -> HistoricalResponse:
        path, params = request.target()
        payload, received_at = self._get(path, params, MAX_BYTES)
        return parse_response(request, payload, received_at)

    def account_headroom(self) -> int:
        """Return only included daily units remaining. Discard the private account body."""
        payload, _ = self._get("/api/user", {"fmt": "json"}, MAX_ACCOUNT_BYTES)
        return _account_headroom(payload)

    def _get(self, path: str, params: dict[str, str], max_bytes: int) -> tuple[bytes, datetime]:
        query = urlencode({**params, "api_token": self._api_key})
        # Direct HTTPS bypasses ambient proxies and implements no redirect handling.
        connection = HTTPSConnection(HOST, timeout=15)
        try:
            connection.request("GET", f"{path}?{query}", headers={"Accept-Encoding": "identity"})
            with connection.getresponse() as response:
                if response.status != 200:
                    error = _status_error(response.status)
                    if response.status in (429, 503):
                        now = datetime.now(UTC)
                        deadlines = (
                            _retry_deadline(value.strip(" \t"), now)
                            for name, value in response.getheaders()
                            if name.lower() == "retry-after"
                        )
                        error.retry_at = max(
                            (deadline for deadline in deadlines if deadline is not None),
                            default=None,
                        )
                    raise error
                _check_body_headers(response, max_bytes)
                payload = response.read(max_bytes + 1)
                received_at = datetime.now(UTC)
                if len(payload) > max_bytes:
                    raise EodhdRejected("response_too_large")
                if response.length not in (None, 0):
                    raise EodhdRejected("incomplete_response")
        except (HTTPException, OSError):
            raise EodhdRejected("transport_error") from None
        finally:
            connection.close()
        return payload, received_at
