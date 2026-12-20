"""Synthetic EODHD responses and a transport with no network access."""

import io
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from http.client import HTTPException, HTTPMessage, HTTPResponse

import pytest

from quant_platform.data import eodhd

DAY = date(2000, 1, 3)
RECEIPT = datetime(2026, 11, 30, tzinfo=UTC)
PRICE = {
    "date": DAY.isoformat(),
    "open": 10,
    "high": 11,
    "low": 9,
    "close": 10.25,
    "adjusted_close": 4.125,
    "volume": 100,
}


def request(endpoint: eodhd.Endpoint = "eod") -> eodhd.HistoricalRequest:
    return eodhd.HistoricalRequest(endpoint, "TEST.US", DAY, DAY)


def test_observations_retain_separate_provider_conventions():
    payload = json.dumps([PRICE]).encode()
    result = eodhd.parse_response(request(), payload, RECEIPT)
    assert result.received_at == RECEIPT
    assert result.payload == payload
    assert result.observations == (
        eodhd.DailyPrice(
            DAY, Decimal(10), Decimal(11), Decimal(9), Decimal("10.25"), Decimal("4.125"), 100
        ),
    )
    dividend = eodhd.parse_response(
        request("div"),
        b'[{"date":"2000-01-03","value":0.125,"unadjustedValue":0.25,"paymentDate":null}]',
        RECEIPT,
    )
    assert dividend.observations == (
        eodhd.Dividend(DAY, Decimal("0.125"), Decimal("0.25"), None, None, None, None),
    )
    split = eodhd.parse_response(
        request("splits"), b'[{"date":"2000-01-03","split":"1/5"}]', RECEIPT
    )
    assert split.observations == (eodhd.Split(DAY, Decimal(1), Decimal(5)),)
    assert eodhd.parse_response(request("div"), b"[]", RECEIPT).observations == ()


def test_inventory_preserves_unverified_provider_codes_and_both_modes():
    active = eodhd.HistoricalRequest("exchange-symbol-list", "US", delisted=False)
    inactive = eodhd.HistoricalRequest("exchange-symbol-list", "US", delisted=True)
    assert active.target()[1]["delisted"] == "0"
    assert inactive.target()[1]["delisted"] == "1"
    payload = (
        b'[{"Code":"TEST","Name":"Synthetic Inc","Exchange":"NYSE","Type":"Common Stock",'
        b'"Currency":"USD","Isin":null}]'
    )
    response = eodhd.parse_response(inactive, payload, RECEIPT)
    assert response.request == inactive
    assert response.observations == (
        eodhd.InventoryListing("TEST", "Synthetic Inc", "NYSE", "USD", "Common Stock", None),
    )
    exchange = eodhd.parse_response(
        eodhd.HistoricalRequest("exchanges-list"),
        b'[{"Code":"US","Name":"Synthetic","Country":"USA","OperatingMIC":"XNYS,XNAS"}]',
        RECEIPT,
    )
    assert exchange.observations == (eodhd.Exchange("US", "Synthetic", "XNYS,XNAS", "USA", None),)


@pytest.mark.parametrize(
    "payload",
    [
        b'{"error":"untrusted message"}',
        b'[{"date":"2000-01-03","date":"2000-01-03"}]',
        b"[NaN]",
        b"[" * 2_000 + b"]" * 2_000,
        b"\xff",
        json.dumps([PRICE, PRICE]).encode(),
        json.dumps([{**PRICE, "date": "2000-01-04"}]).encode(),
        json.dumps([{**PRICE, "high": 9}]).encode(),
        json.dumps([{**PRICE, "volume": True}]).encode(),
        json.dumps([{**PRICE, "adjusted_close": -0.125}]).encode(),
        json.dumps([{**PRICE, "adjusted_close": 1e-200}]).encode(),
    ],
)
def test_malformed_prices_fail_closed(payload):
    with pytest.raises(eodhd.EodhdRejected, match="^invalid_response$"):
        eodhd.parse_response(request(), payload, RECEIPT)


@pytest.mark.parametrize(
    ("value", "unadjusted"),
    [
        (b"-0.125", b"1"),
        (b"1", b"-1.01e18"),
        (b"1", b"-1e-25"),
        (b"1", b"true"),
        (b"1", b'"-0.125"'),
        (b"1", b"-Infinity"),
    ],
)
def test_dividend_sign_exception_keeps_field_and_numeric_bounds(value, unadjusted):
    payload = b'[{"date":"2000-01-03","value":%s,"unadjustedValue":%s}]' % (value, unadjusted)
    with pytest.raises(eodhd.EodhdRejected, match="^invalid_response$"):
        eodhd.parse_response(request("div"), payload, RECEIPT)


@pytest.mark.parametrize("symbol", ["../TEST.US", "TEST.US?api_token=x", "TEST.US%2f", "TEST"])
def test_invalid_symbols_are_rejected_before_transport(monkeypatch, symbol):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid request reached transport")

    monkeypatch.setattr(eodhd, "HTTPSConnection", forbidden)
    with pytest.raises(eodhd.EodhdRejected, match="^invalid_request$"):
        eodhd.Eodhd("synthetic-key").fetch(eodhd.HistoricalRequest("eod", symbol, DAY, DAY))


class FakeResponse:
    length = 0

    def __init__(self, status, payload=b"[]"):
        self.status = status
        self.payload = payload
        self.headers = HTTPMessage()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def getheaders(self):
        return []

    def read(self, limit):
        assert limit in (eodhd.MAX_BYTES + 1, eodhd.MAX_ACCOUNT_BYTES + 1)
        assert self.status == 200
        return self.payload[:limit]


@pytest.mark.parametrize(
    ("status", "error"),
    [(302, "redirect_blocked"), (403, "access_denied"), (429, "rate_limited")],
)
def test_transport_rejects_http_errors_without_reading_bodies(monkeypatch, status, error):
    calls = []

    class Connection:
        def __init__(self, host, *, timeout):
            assert (host, timeout) == ("eodhd.com", 15)

        def request(self, method, target, *, headers):
            calls.append(method)
            assert target == (
                "/api/eod/TEST.US?fmt=json&from=2000-01-03&to=2000-01-03&api_token=synthetic-key"
            )
            assert headers == {"Accept-Encoding": "identity"}

        def getresponse(self):
            return FakeResponse(status, b"synthetic-key")

        def close(self):
            calls.append("close")

    monkeypatch.setattr(eodhd, "HTTPSConnection", Connection)
    with pytest.raises(eodhd.EodhdRejected, match=f"^{error}$"):
        eodhd.Eodhd("synthetic-key").fetch(request())
    assert calls == ["GET", "close"]


def test_transport_bounds_payload_and_sanitizes_transport_exceptions(monkeypatch):
    def run(response):
        class Connection:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                if isinstance(response, Exception):
                    raise response
                return response

            def close(self):
                pass

        monkeypatch.setattr(eodhd, "HTTPSConnection", Connection)
        return eodhd.Eodhd("synthetic-key").fetch(request())

    monkeypatch.setattr(eodhd, "MAX_BYTES", 10)
    with pytest.raises(eodhd.EodhdRejected, match="^response_too_large$"):
        run(FakeResponse(200, b"x" * 11))
    with pytest.raises(eodhd.EodhdRejected, match="^transport_error$"):
        run(HTTPException("synthetic-key"))
    incomplete = FakeResponse(200)
    incomplete.length = 1
    with pytest.raises(eodhd.EodhdRejected, match="^incomplete_response$"):
        run(incomplete)
    assert run(FakeResponse(200)).observations == ()
    assert eodhd.key_configured("synthetic-key")
    assert not eodhd.key_configured("synthetic-key\n")
    assert not eodhd.key_configured(None)


@pytest.mark.parametrize(
    ("headers", "body", "error"),
    [
        (b"Content-Length: 2\r\n", b"[]", None),
        (b"Connection: close\r\n", b"[]", None),
        (b"Transfer-Encoding: chunked\r\n", b"2\r\n[]\r\n0\r\n\r\n", None),
        (b"Content-Length: 2\r\nContent-Length: 3\r\n", b"[]x", "invalid_response_framing"),
        (b"Content-Length: +2\r\n", b"[]", "invalid_response_framing"),
        (b"malformed header\r\nContent-Length: 2\r\n", b"[]", "invalid_response_framing"),
        (b"Transfer-Encoding: gzip, chunked\r\n", b"[]", "invalid_response_framing"),
        (
            b"Transfer-Encoding: chunked\r\nContent-Length: 2\r\n",
            b"2\r\n[]\r\n0\r\n\r\n",
            "invalid_response_framing",
        ),
        (b"Content-Encoding: gzip\r\n", b"[]", "unsupported_content_encoding"),
        (b"Content-Length: 8000001\r\n", b"[]", "response_too_large"),
    ],
)
def test_inventory_requires_unambiguous_http_body(monkeypatch, headers, body, error):
    class Socket:
        def makefile(self, mode):
            assert mode == "rb"
            return io.BytesIO(b"HTTP/1.1 200 OK\r\n" + headers + b"\r\n" + body)

    class Response(HTTPResponse):
        def read(self, *args):
            assert error is None, "Response body read after header rejection"
            return super().read(*args)

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            response = Response(Socket())
            response.begin()
            return response

        def close(self):
            pass

    monkeypatch.setattr(eodhd, "HTTPSConnection", Connection)
    source = eodhd.Eodhd("synthetic-key")
    inventory = eodhd.HistoricalRequest("exchange-symbol-list", "US", delisted=False)
    if error is None:
        assert source.fetch(inventory).payload == b"[]"
    else:
        with pytest.raises(eodhd.EodhdRejected, match=f"^{error}$"):
            source.fetch(inventory)


@pytest.mark.parametrize(
    "extension",
    [rb'[null, {"ignored": "synthetic\u002dkey"}]', rb'{"synthetic\u002dkey": null}'],
)
def test_archive_rejects_escaped_credentials_in_ignored_inventory_fields(extension):
    inventory = eodhd.HistoricalRequest("exchange-symbol-list", "US", delisted=False)
    prefix = (
        b'[{"Code":"TEST","Name":"Synthetic","Exchange":"NYSE","Type":"Common Stock","extension":'
    )
    payload = prefix + extension + b"}]"
    assert len(eodhd.parse_response(inventory, payload, RECEIPT).observations) == 1
    with pytest.raises(eodhd.EodhdRejected, match="^credential_in_archive_input$"):
        eodhd.parse_response(inventory, payload, RECEIPT, archive_key="synthetic-key")


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"apiRequests":19,"dailyRateLimit":20,"extraLimit":500,"email":"synthetic"}', 1),
        (b'{"apiRequests":21,"dailyRateLimit":20}', 0),
        (b'{"apiRequests":true,"dailyRateLimit":20}', None),
        (b'{"apiRequests":0,"apiRequests":19,"dailyRateLimit":20}', None),
        (b'{"apiRequests":0,"dailyRateLimit":20,"private":NaN}', None),
        (b'{"apiRequests":0,"extraLimit":500}', None),
        (b'{"apiRequests":"0","dailyRateLimit":20}', None),
    ],
)
def test_account_meter_only_exposes_included_headroom(monkeypatch, body, expected):
    class Connection:
        def __init__(self, host, *, timeout):
            assert (host, timeout) == ("eodhd.com", 15)

        def request(self, method, target, *, headers):
            assert (method, target) == ("GET", "/api/user?fmt=json&api_token=synthetic-key")
            assert headers == {"Accept-Encoding": "identity"}

        def getresponse(self):
            return FakeResponse(200, body)

        def close(self):
            pass

    monkeypatch.setattr(eodhd, "HTTPSConnection", Connection)
    source = eodhd.Eodhd("synthetic-key")
    if expected is None:
        with pytest.raises(eodhd.EodhdRejected, match="^invalid_account_meter$"):
            source.account_headroom()
    else:
        assert source.account_headroom() == expected


@pytest.mark.parametrize(
    ("status", "headers", "delay"),
    [
        (429, [("Retry-After", "3600")], 3600),
        (429, [("Retry-After", "Mon, 30 Nov 2026 01:00:00 GMT")], 3600),
        (429, [("Retry-After", "synthetic-private-field")], None),
        (429, [("Retry-After", "1"), ("retry-after", " 3600\t")], 3600),
        (
            503,
            [
                ("Retry-After", "synthetic-private-field"),
                ("Retry-After", "Mon, 30 Nov 2026 01:00:00 GMT"),
                ("Retry-After", "1"),
            ],
            3600,
        ),
    ],
)
def test_retry_after_uses_latest_valid_deadline(monkeypatch, status, headers, delay):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return RECEIPT.astimezone(tz)

    class Limited(FakeResponse):
        def getheaders(self):
            return headers

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return Limited(status, b"synthetic-private-body")

        def close(self):
            pass

    monkeypatch.setattr(eodhd, "datetime", Clock)
    monkeypatch.setattr(eodhd, "HTTPSConnection", Connection)
    error = "rate_limited" if status == 429 else "http_error"
    with pytest.raises(eodhd.EodhdRejected, match=f"^{error}$") as raised:
        eodhd.Eodhd("synthetic-key").account_headroom()
    expected = RECEIPT + timedelta(seconds=delay) if delay is not None else None
    assert raised.value.retry_at == expected


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("Currency", "private-value", "invalid_inventory_currency"),
        ("Type", {"unexpected": "private-value"}, "invalid_inventory_type"),
        ("Code", [], "invalid_inventory_code"),
        ("Isin", "private-value\n", "invalid_inventory_isin"),
    ],
)
def test_invalid_inventory_reports_only_curated_field_code(field, value, code):
    row = {"Code": "TEST", "Name": "Candidate", "Exchange": "US", "Type": "Common Stock"}
    row[field] = value
    payload = json.dumps([row]).encode()
    scope = eodhd.HistoricalRequest("exchange-symbol-list", "US", delisted=True)
    with pytest.raises(eodhd.EodhdRejected, match=f"^{code}$"):
        eodhd.parse_response(scope, payload, RECEIPT)


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (b'{"error":"private-value"}', "invalid_inventory_envelope"),
        (b'["private-value"]', "invalid_inventory_row"),
        (b"[{},{}]", "inventory_row_limit"),
    ],
)
def test_inventory_shape_diagnostics_are_bounded(payload, code, monkeypatch):
    monkeypatch.setattr(eodhd, "MAX_ROWS", 1)
    scope = eodhd.HistoricalRequest("exchange-symbol-list", "US", delisted=False)
    with pytest.raises(eodhd.EodhdRejected, match=f"^{code}$"):
        eodhd.parse_response(scope, payload, RECEIPT)
