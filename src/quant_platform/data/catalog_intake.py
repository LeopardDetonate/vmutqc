# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Shared headline, SEC filing and transient numeric-indicator adapters."""

import json
import re
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, DecimalException
from email.utils import parsedate_to_datetime
from math import isfinite
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5
from xml.etree import ElementTree

from quant_platform.data.company_aliases import CandidateMatcher, aliases
from quant_platform.data.economic import ARCHIVE_SERIES, EconomicObservation, EconomicStore
from quant_platform.data.registry import Registry
from quant_platform.data.source_catalog import (
    Catalog,
    Source,
    fetch_bytes,
    host_group,
    is_approved_feed_url,
    require_sec_contact,
)
from quant_platform.data.source_permissions import capture_allowed
from quant_platform.data.source_routes import routes
from quant_platform.domain.instruments import AssetClass
from quant_platform.information import Information, InformationStore
from quant_platform.operations import Operations

_ATOM = "{http://www.w3.org/2005/Atom}"


def _published(value: str, received: datetime) -> datetime | None:
    if not value:
        return None
    try:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            parsed = parsedate_to_datetime(value)
        # Missing zone or date-only values do not establish an exact release time.
        if parsed.utcoffset() is None:
            return None
        if parsed > received:
            raise ValueError("Future publication timestamp")
        return parsed.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        # Invalid dates should not be interpreted as historical availability.
        return None


def _item(
    source: Source,
    title: str,
    url: str,
    published: datetime | None,
    received: datetime,
    identity: str = "",
    byline: str = "",
) -> Information:
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Invalid evidence link")
    # Source-scoped IDs preserve overlapping feeds and changed headlines as distinct evidence.
    label = (
        f"SEC EDGAR · {source.url.rsplit('/', 1)[-1].removesuffix('.json')}"
        if source.kind == "sec"
        else f"{source.provider}:{source.title}"[:100]
    )
    key = f"catalog:{source.id}:{identity}:{url}:{title}:{published}:{label}"
    if byline:
        key += f":byline:{byline}"
    return Information(
        uuid5(NAMESPACE_URL, key),
        label,
        title[:500],
        url,
        "",
        published,
        received,
        (),
        "routine",
        byline,
    )


def parse_headlines(
    source: Source, raw: bytes, received: datetime
) -> tuple[list[Information], int]:
    if len(raw) > 2_000_000:
        raise ValueError("Headline response too large")
    try:
        text = raw.decode("utf-8-sig")
        if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
            raise ValueError("Unsupported XML declaration")
        root = ElementTree.fromstring(text)
    except (ValueError, ElementTree.ParseError, UnicodeError):
        raise ValueError("Invalid RSS or Atom feed") from None
    atom = root.tag == f"{_ATOM}feed"
    if atom:
        nodes = root.findall(f"{_ATOM}entry")
    elif root.tag == "rss" and root.find("channel") is not None:
        nodes = root.findall("./channel/item")
    else:
        raise ValueError("Unsupported RSS or Atom feed format")
    if len(nodes) > 500:
        raise ValueError("Feed exceeds item limit")
    result: list[Information] = []
    rejected = 0
    for node in nodes:
        if atom:
            title = node.findtext(f"{_ATOM}title") or ""
            links = [
                link.get("href", "")
                for link in node.findall(f"{_ATOM}link")
                if link.get("rel", "alternate") == "alternate"
            ]
            url = next(iter(links), "")
            # 'updated' is not an original publication time; leave missing publication unknown.
            published = node.findtext(f"{_ATOM}published") or ""
            byline = node.findtext(f"{_ATOM}author/{_ATOM}name") or ""
        else:
            title = node.findtext("title") or ""
            url = node.findtext("link") or ""
            published = node.findtext("pubDate") or ""
            # RSS author can be an email address; do not store it. DC creator is
            # a publisher-reported label, not verified speaker identity.
            byline = node.findtext("{http://purl.org/dc/elements/1.1/}creator") or ""
        try:
            result.append(
                _item(
                    source,
                    " ".join(title.split()),
                    url.strip(),
                    _published(published.strip(), received),
                    received,
                    byline=" ".join(byline.split())[:200] if "@" not in byline else "",
                )
            )
        except ValueError:
            rejected += 1
    if nodes and not result:
        raise ValueError("Feed contained no valid headline records")
    return result, rejected


_SEC_FORMS = frozenset(
    {
        "8-K",
        "8-K/A",
        "10-K",
        "10-K/A",
        "10-Q",
        "10-Q/A",
        "6-K",
        "6-K/A",
        "20-F",
        "20-F/A",
        "40-F",
        "40-F/A",
        "S-1",
        "F-1",
        "4",
    }
)


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("Unexpected provider response object")
    return cast(dict[str, object], value)


def parse_filings(source: Source, raw: bytes, received: datetime) -> tuple[list[Information], int]:
    try:
        data = _object(json.loads(raw))
        cik = int(str(data.get("cik")))
        if source.url != f"https://data.sec.gov/submissions/CIK{cik:010d}.json":
            raise ValueError("SEC issuer identity mismatch")
        name = data.get("name")
        if not isinstance(name, str):
            raise ValueError("Missing issuer name")
        recent = _object(_object(data.get("filings")).get("recent"))
        columns: list[list[object]] = []
        for key in ("form", "accessionNumber", "acceptanceDateTime", "filingDate"):
            value = recent.get(key)
            if not isinstance(value, list):
                raise ValueError("Missing filing columns")
            columns.append(cast(list[object], value))
        if len({len(col) for col in columns}) != 1:
            raise ValueError("Mismatched filing columns")
        records: list[Information] = []
        rejected = 0
        for form, accession, accepted, filing_date in zip(*columns, strict=True):
            if not isinstance(form, str) or form not in _SEC_FORMS:
                continue
            if not isinstance(accession, str) or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession):
                rejected += 1
                continue
            if not isinstance(filing_date, str) or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}", filing_date
            ):
                rejected += 1
                continue
            link = (
                f"https://www.sec.gov/Archives/edgar/data/{cik}/"
                f"{accession.replace('-', '')}/{accession}-index.htm"
            )
            records.append(
                _item(
                    source,
                    f"{name} · {form} · {filing_date}",
                    link,
                    _published(str(accepted or ""), received),
                    received,
                    accession,
                )
            )
            if len(records) >= 100:
                break
        return records, rejected
    except (ValueError, TypeError, UnicodeError, OverflowError):
        raise ValueError("Invalid SEC submissions content; no filings imported") from None


def _valid(source: Source) -> bool:
    if source.kind == "feed":
        return is_approved_feed_url(source.provider, source.url)
    if source.kind == "sec":
        return source.provider == "sec" and bool(
            re.fullmatch(r"https://data\.sec\.gov/submissions/CIK\d{10}\.json", source.url)
        )
    if source.kind == "valet":
        return source.provider == "valet" and bool(
            re.fullmatch(
                r"https://www\.bankofcanada\.ca/valet/series/[A-Za-z0-9_.-]{1,150}", source.url
            )
        )
    return source.provider == "wdi" and bool(
        re.fullmatch(r"https://api\.worldbank\.org/v2/indicator/[A-Za-z0-9_.-]{1,100}", source.url)
    )


def refresh_source(data: Path, id_: str) -> dict[str, int]:
    source = Catalog(data / "sources.sqlite").get(id_)
    if not _valid(source) or source.kind not in ("feed", "sec"):
        raise ValueError("Source is not an approved headline or filing adapter")
    ops = Operations(data / "operations.sqlite")
    settings = ops.settings()
    if not capture_allowed(source, settings):
        raise ValueError("Record source retention rights before acquisition")
    require_sec_contact(source.url)
    route = routes(settings).get(source.id)
    started = ops.claim_catalog(source.id, host_group(source.provider), timedelta(minutes=30))
    try:
        raw = fetch_bytes(source.url, max_bytes=2_000_000 if source.kind == "feed" else 6_000_000)
        received = datetime.now(UTC)
        items, rejected = (
            parse_headlines(source, raw, received)
            if source.kind == "feed"
            else parse_filings(source, raw, received)
        )
        if not capture_allowed(source, ops.settings()):
            raise ValueError("Source capture permission was revoked")
        # Matching is local, bounded, and does not establish instrument links.
        configured = aliases(settings)
        registry = data / "registry.sqlite"
        matcher = CandidateMatcher(
            configured,
            (
                x.listing.instrument_id
                for x in Registry(registry, read_only=True).listings()
                if x.asset_class == AssetClass.EQUITY
            )
            if configured and registry.is_file()
            else (),
        )
        inserted = InformationStore(data / "information.sqlite").append(
            items,
            catalog_source=source.id,
            routed_listing=route[0] if route else None,
            candidate_matches={item.id: matcher.match(item.title) for item in items},
        )
    except (ValueError, OSError, sqlite3.Error):
        ops.finish_catalog(
            source.id, started, "failed", "Failed; inspect source response, access or storage"
        )
        raise
    ops.finish_catalog(
        source.id,
        started,
        "success",
        f"Success: {inserted} new, {rejected} invalid records",
        received=len(items),
        inserted=inserted,
        rejected=rejected,
    )
    return {"inserted": inserted, "rejected": rejected, "received": len(items)}


def parse_indicator(raw: bytes, code: str) -> list[dict[str, object]]:
    payload: object = json.loads(raw)
    if not isinstance(payload, list):
        raise ValueError("Invalid World Bank indicator response")
    page = cast(list[object], payload)
    if len(page) != 2:
        raise ValueError("Invalid World Bank indicator response")
    metadata, values = page
    if int(str(_object(metadata).get("pages"))) != 1 or not isinstance(values, list):
        raise ValueError("Incomplete or missing indicator observations")
    rows: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    for value in cast(list[object], values):
        row = _object(value)
        if _object(row.get("indicator")).get("id") != code:
            raise ValueError("Unexpected World Bank indicator identity")
        year, country, amount = row.get("date"), row.get("countryiso3code"), row.get("value")
        if (
            not isinstance(year, str)
            or not re.fullmatch(r"\d{4}", year)
            or country not in ("CAN", "USA")
        ):
            raise ValueError("Unexpected indicator country or period")
        if amount is not None and (
            not isinstance(amount, (int, float)) or isinstance(amount, bool) or not isfinite(amount)
        ):
            raise ValueError("Invalid indicator value")
        identity = (year, str(country))
        if identity in seen:
            raise ValueError("Duplicate indicator period")
        seen.add(identity)
        rows.append({"year": year, "country": country, "value": amount})
    return rows


def parse_valet_observations(raw: bytes, code: str) -> list[dict[str, object]]:
    data = _object(json.loads(raw))
    if code not in _object(data.get("seriesDetail")):
        raise ValueError("Unexpected Valet series identity")
    observations = data.get("observations")
    if not isinstance(observations, list):
        raise ValueError("Missing or excessive Valet observations")
    items = cast(list[object], observations)
    if len(items) > 500:
        raise ValueError("Missing or excessive Valet observations")
    rows: list[dict[str, object]] = []
    for item in items:
        row = _object(item)
        period = row.get("d")
        value = _object(row.get(code)).get("v")
        if not isinstance(period, str) or not re.fullmatch(r"[0-9A-Za-z-]{4,20}", period):
            raise ValueError("Invalid Valet observation period")
        # Some series are categorical (e.g. auction dates); retain publisher text.
        if value is not None and not isinstance(value, str):
            raise ValueError("Invalid Valet observation value")
        rows.append({"year": period, "country": "Canada / published series", "value": value})
    return rows


def preview_indicator(data: Path, id_: str, *, archive: bool = False) -> dict[str, object]:
    source = Catalog(data / "sources.sqlite").get(id_)
    if source.kind not in ("wdi", "valet") or not _valid(source):
        raise ValueError("Select a supported numeric or macro series")
    code = source.url.rsplit("/", 1)[-1]
    if archive and (source.kind != "valet" or code != ARCHIVE_SERIES):
        raise ValueError("Only the reviewed Bank of Canada policy-rate series can be archived")
    ops = Operations(data / "operations.sqlite")
    started = ops.claim_catalog(id_, host_group(source.provider), timedelta(minutes=5))
    inserted = 0
    try:
        if source.kind == "valet":
            url = f"https://www.bankofcanada.ca/valet/observations/{code}/json?recent=90"
            observations = parse_valet_observations(fetch_bytes(url), code)
        else:
            url = (
                f"https://api.worldbank.org/v2/country/CAN;USA/indicator/{code}"
                "?source=2&format=json&per_page=200"
            )
            observations = parse_indicator(fetch_bytes(url), code)
        received = datetime.now(UTC)
        if archive:
            versions = [
                EconomicObservation(
                    code,
                    date.fromisoformat(str(row["year"])),
                    received,
                    Decimal(str(row["value"])) if row["value"] is not None else None,
                )
                for row in observations
            ]
            if not versions:
                raise ValueError("No policy-rate observations returned")
            inserted = EconomicStore(data / "economic.sqlite").append(versions)
    except (ValueError, OSError, sqlite3.Error, DecimalException):
        ops.finish_catalog(id_, started, "failed", "Preview failed")
        raise
    ops.finish_catalog(
        id_,
        started,
        "success",
        (
            f"Success: {inserted} economic versions stored"
            if archive
            else "Preview retrieved; observations not saved"
        ),
        received=len(observations),
        inserted=inserted if archive else None,
    )
    return {
        "source": source.title,
        "code": code,
        "retrieved_at": received.isoformat(),
        "observations": observations,
        "archived": archive,
        "inserted": inserted,
        "historical_availability_verified": False,
    }
