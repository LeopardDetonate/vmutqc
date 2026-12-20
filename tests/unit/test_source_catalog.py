# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Contract fixtures; these tests never request a live source."""

import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from quant_platform.data.alternative_preview import parse_preview
from quant_platform.data.catalog_intake import (
    parse_filings,
    parse_headlines,
    parse_indicator,
    parse_valet_observations,
)
from quant_platform.data.catalog_jobs import configure, enabled
from quant_platform.data.source_catalog import (
    Catalog,
    parse_directory,
    parse_sec_catalog,
    parse_valet_catalog,
    parse_wdi_catalog,
    seeds,
)
from quant_platform.information import InformationStore
from quant_platform.operations import Operations


def test_bundled_candidate_inventory_is_unique() -> None:
    rows = seeds()
    assert len(rows) >= 1100
    assert len({s.id for s in rows}) == len({s.url for s in rows}) == len(rows)
    assert Counter(s.provider for s in rows)["sec"] == 1000
    assert all(s.reference.startswith("https://") for s in rows)


def test_directory_restricts_links_and_deduplicates() -> None:
    raw = b"""<a href="https://www150.statcan.gc.ca/n1/rss/dai-quo/18-eng.atom">prices</a>
    <a href="https://www150.statcan.gc.ca/n1/rss/dai-quo/18-eng.atom">other label</a>
    <a href="https://www150.statcan.gc.ca.evil.example/n1/rss/dai-quo/18-eng.atom">bad</a>
    <a href="http://127.0.0.1/feed">bad</a>"""
    rows = parse_directory("statcan", raw)
    assert len(rows) == 1
    assert rows[0].title == "Prices and price indexes"
    with pytest.raises(ValueError):
        parse_directory("statcan", b"<html>No feeds</html>")


def test_sec_index_deduplicates_share_classes_and_stable_source(tmp_path: Path) -> None:
    raw = json.dumps(
        {
            "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple"},
            "1": {"cik_str": 320193, "ticker": "AAPL-X", "title": "Apple"},
        }
    ).encode()
    rows = parse_sec_catalog(raw)
    assert len(rows) == 1
    assert rows[0].title == "Apple (AAPL, AAPL-X)"
    catalog = Catalog(tmp_path / "sources.sqlite")
    assert catalog.add(rows) == 1
    assert catalog.get(rows[0].id) == rows[0]
    assert len(catalog.all()) == len(seeds())


def test_feed_availability_and_retry(tmp_path: Path) -> None:
    source = next(s for s in seeds() if s.provider == "statcan")
    raw = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Prices</title>
    <link href="https://example.org/report"/><updated>2026-01-01T13:00:00Z</updated>
    </entry><entry><title>Bad link</title><link href="javascript:bad"/></entry></feed>"""
    received = datetime(2026, 1, 2, tzinfo=UTC)
    rows, rejected = parse_headlines(source, raw, received)
    assert len(rows) == rejected == 1
    assert rows[0].published_at is None
    store = InformationStore(tmp_path / "information.sqlite")
    assert store.append(rows) == 1
    later, _ = parse_headlines(source, raw, received + timedelta(days=1))
    assert store.append(later) == 0
    assert store.recent(received - timedelta(seconds=1)) == []
    assert len(store.recent(received)) == 1
    with pytest.raises(ValueError):
        parse_headlines(source, b'<!DOCTYPE foo [<!ENTITY a "bad">]><rss/>', received)


def test_sec_filings_validate_identity_and_real_availability() -> None:
    source = next(s for s in seeds() if s.title == "AAPL")
    payload = {
        "cik": "0000320193",
        "name": "Apple",
        "filings": {
            "recent": {
                "form": ["8-K", "10-Q"],
                "accessionNumber": ["0000320193-26-000001", "bad"],
                "acceptanceDateTime": ["2026-01-01T12:00:00Z", ""],
                "filingDate": ["2026-01-01", "2026-01-01"],
            }
        },
    }
    received = datetime(2026, 1, 2, tzinfo=UTC)
    rows, rejected = parse_filings(source, json.dumps(payload).encode(), received)
    assert len(rows) == rejected == 1
    assert rows[0].published_at == datetime(2026, 1, 1, 12, tzinfo=UTC)
    assert rows[0].available_at == received and rows[0].listings == ()
    renamed, _ = parse_filings(
        replace(source, title="Renamed ticker"), json.dumps(payload).encode(), received
    )
    assert renamed == rows
    payload["cik"] = "123"
    with pytest.raises(ValueError):
        parse_filings(source, json.dumps(payload).encode(), received)


def test_numeric_discovery_and_transient_parsers() -> None:
    pages, rows = parse_wdi_catalog(b'[{"pages":2},[{"id":"NY.GDP.MKTP.CD","name":"GDP"}]]')
    assert pages == 2 and rows[0].kind == "wdi"
    raw = b"""[{"pages":1},[{"indicator":{"id":"GDP"},"date":"2024",
    "countryiso3code":"CAN","value":123.5}]]"""
    assert parse_indicator(raw, "GDP")[0]["value"] == 123.5
    with pytest.raises(ValueError):
        parse_indicator(raw, "wrong")
    valet = parse_valet_catalog(b'{"series":{"A.BCPI":{"label":"Commodity prices"}}}')
    assert valet[0].kind == "valet"
    assert (
        parse_valet_observations(
            b'{"seriesDetail":{"A.BCPI":{}},"observations":[{"d":"2024","A.BCPI":{"v":"1.5"}}]}',
            "A.BCPI",
        )[0]["value"]
        == "1.5"
    )


def test_schedule_explicit_and_numeric_preview_only(tmp_path: Path) -> None:
    rows = seeds()
    id_ = next(s.id for s in rows if s.kind == "feed")
    numeric = next(s.id for s in rows if s.kind == "valet")
    ops = Operations(tmp_path / "operations.sqlite")
    assert enabled(ops.settings()) == ()
    configure(tmp_path, [id_])
    assert enabled(ops.settings()) == (id_,)
    with pytest.raises(ValueError):
        configure(tmp_path, [numeric])
    assert enabled(ops.settings()) == (id_,)
    configure(tmp_path, [])
    assert enabled(ops.settings()) == ()


def test_public_previews_reject_invalid_links() -> None:
    assert parse_preview("gdelt", b'{"articles":[{"title":"News","url":"http://bad"}]}') == []
    payload = b"""{"posts":[{"uri":"at://did:plc:abc/app.bsky.feed.post/key",
    "author":{"handle":"example.org"},"record":{"text":"never save"}}]}"""
    rows = parse_preview("bluesky", payload)
    assert rows[0]["url"] == "https://bsky.app/profile/did:plc:abc/post/key"
    assert "never save" not in str(rows)


@pytest.mark.parametrize("raw", [b"null", b"{}", b"[]", b"[{}]", b"[{}, [], 1]"])
def test_world_bank_requires_two_element_page(raw: bytes) -> None:
    with pytest.raises(ValueError):
        parse_wdi_catalog(raw)
    with pytest.raises(ValueError):
        parse_indicator(raw, "GDP")


@pytest.mark.parametrize("raw", [b"null", b"[]", b"42", b'"text"'])
def test_preview_rejects_non_object_json(raw: bytes) -> None:
    with pytest.raises(ValueError):
        parse_preview("gdelt", raw)


def test_valet_rejects_oversized_observation_list() -> None:
    raw = json.dumps({"seriesDetail": {"GDP": {}}, "observations": [None] * 501}).encode()
    with pytest.raises(ValueError, match="excessive"):
        parse_valet_observations(raw, "GDP")
