# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Discover actual official source identifiers, not fabricated combinations of URLs.

Catalog discovery stores metadata only. Acquisition is a separate explicit action.
"""

import hashlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Iterable
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal, cast
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from quant_platform.data.expanded_feeds import (
    DIRECTORY_ADDITIONS,
    REVIEW_REQUIRED,
    approved_extra_feed,
)
from quant_platform.data.expanded_feeds import (
    SEEDS as EXTRA_SEEDS,
)
from quant_platform.data.sec_seeds import ISSUERS
from quant_platform.operations import NotDue, Operations

Kind = Literal["feed", "sec", "wdi", "valet"]
CANADA = "https://www.canada.ca/en/news/subscribe-emails.html"
STATCAN = "https://www.statcan.gc.ca/en/sc/rss"
SEC_INDEX = "https://www.sec.gov/files/company_tickers.json"
VALET_INDEX = "https://www.bankofcanada.ca/valet/lists/series/json"
WDI_INDEX = "https://api.worldbank.org/v2/indicator?format=json&source=2&per_page=1000"

# These official indexes were reviewed, not their individual network responses.
DIRECTORIES: dict[str, tuple[str, str]] = {
    "canada": (CANADA, "Government of Canada"),
    "statcan": (STATCAN, "Statistics Canada"),
    "bls": ("https://www.bls.gov/feed/", "US Bureau of Labor Statistics"),
    "fed": ("https://www.federalreserve.gov/feeds/feeds.htm", "Federal Reserve"),
    "ecb": ("https://www.ecb.europa.eu/home/html/rss.en.html", "European Central Bank"),
    "eia": ("https://www.eia.gov/tools/rssfeeds/", "US Energy Information Administration"),
    "boc": ("https://www.bankofcanada.ca/rss-feeds/", "Bank of Canada"),
    "sec": (SEC_INDEX, "SEC EDGAR"),
    "wdi": (WDI_INDEX, "World Bank WDI"),
    "valet": (VALET_INDEX, "Bank of Canada Valet"),
    **DIRECTORY_ADDITIONS,
}


@dataclass(frozen=True, slots=True)
class Source:
    id: str
    provider: str
    title: str
    kind: Kind
    url: str
    reference: str
    access: str
    priority: str


def _source(
    provider: str,
    title: str,
    kind: Kind,
    url: str,
    reference: str,
    access: str,
    priority: str = "review",
) -> Source:
    # ID identifies an actual endpoint; do not generate a new source for synonyms.
    identity = hashlib.sha256(url.encode()).hexdigest()[:24]
    return Source(identity, provider, title[:200], kind, url, reference, access, priority)


# Exact, publisher-listed subject IDs; this is not a generated numeric range.
_STATCAN_TOPICS = {
    32: "Agriculture and food",
    21: "Business and consumer services and culture",
    33: "Business performance and ownership",
    42: "Children and youth",
    34: "Construction",
    35: "Crime and justice",
    22: "Digital economy and society",
    36: "Economic accounts",
    37: "Education, training and learning",
    25: "Energy",
    38: "Environment",
    39: "Families, households and marital status",
    10: "Government",
    13: "Health",
    46: "Housing",
    43: "Immigration and ethnocultural diversity",
    11: "Income, pensions, spending and wealth",
    41: "Indigenous peoples",
    12: "International trade",
    14: "Labour",
    15: "Languages",
    16: "Manufacturing",
    44: "Older adults and population aging",
    17: "Population and demography",
    18: "Prices and price indexes",
    89: "Reference",
    20: "Retail and wholesale",
    27: "Science and technology",
    45: "Society and community",
    19: "Statistical methods",
    23: "Transportation",
    24: "Travel and tourism",
    0: "All subjects",
}


def priority(title: str) -> str:
    if re.search(
        r"\b(econom|market|financ|trade|inflation|price|labour|labor|"
        r"employment|energy|monetary|interest|industry|industr|bank|"
        r"manufactur|housing|transport|technology|business|gdp|debt)",
        title,
        re.I,
    ):
        return "high"
    return "review"


@lru_cache(maxsize=1)
def seeds() -> tuple[Source, ...]:
    rows = [
        _source(
            "statcan",
            title,
            "feed",
            f"https://www150.statcan.gc.ca/n1/rss/dai-quo/{code}-eng.atom",
            STATCAN,
            "public feed; headline/link only",
            priority(title),
        )
        for code, title in _STATCAN_TOPICS.items()
    ]
    # Explicit links confirmed in publishers' indexes or by following their links.
    for provider, title, url in (
        ("bls", "Consumer Price Index", "https://www.bls.gov/feed/cpi.rss"),
        ("bls", "Employment Situation", "https://www.bls.gov/feed/empsit.rss"),
        ("fed", "Policy rate announcements", "https://www.federalreserve.gov/feeds/prates.xml"),
        ("ecb", "Press and speeches", "https://www.ecb.europa.eu/rss/press.html"),
    ):
        rows.append(
            _source(
                provider,
                title,
                "feed",
                url,
                DIRECTORIES[provider][0],
                "public feed; headline/link only",
                "high",
            )
        )
    # Exact department/topic filters from the federal publisher's Atom directory.
    for title, dept in (
        ("Department of Finance Canada", "departmentfinance"),
        ("Agriculture and Agri-Food Canada", "agricultureagrifood"),
        ("Canada Border Services Agency", "canadaborderservicesagency"),
        ("Canada Energy Regulator", "nationalenergyboard"),
        ("Canada Infrastructure Bank", "canadainfrastructurebank"),
        ("Canada Revenue Agency", "revenueagency"),
        ("Canadian International Trade Tribunal", "canadianinternationaltradetribunal"),
        ("Competition Bureau Canada", "competitionbureau"),
        ("Employment and Social Development Canada", "departmentofemploymentandsocialdevelopment"),
        ("Environment and Climate Change Canada", "departmentoftheenvironment"),
        ("Global Affairs Canada", "departmentofforeignaffairstradeanddevelopment"),
        ("Housing Infrastructure, and Communities Canada", "officeinfrastructure"),
        ("Innovation, Science and Economic Development Canada", "departmentofindustry"),
        ("Natural Resources Canada", "naturalresourcescanada"),
        ("Public Services and Procurement Canada", "departmentofpublicworksandgovernmentservices"),
        ("Transport Canada", "departmentoftransport"),
        ("Business and industry", "businessandindustry"),
        ("Money and finances", "moneyandfinances"),
    ):
        topic = dept in {"businessandindustry", "moneyandfinances"}
        extended = topic or dept in {"nationalenergyboard", "canadainfrastructurebank"}
        params = {"atomtitle": title}
        if not topic:
            params["dept"] = dept
        params.update(
            {
                "format": "atom",
                "orderBy": "desc",
                "pick": "100" if extended else "50",
                "publishedDate>": "2021-10-25" if extended else "2021-07-23",
                "sort": "publishedDate",
            }
        )
        if topic:
            params["topic"] = dept
        url = f"https://api.io.canada.ca/io-server/gc/news/en/v2?{urlencode(params)}"
        rows.append(
            _source(
                "canada",
                title,
                "feed",
                url,
                CANADA,
                "public feed; headline/link only",
                priority(title),
            )
        )
    for code, title in (
        ("A.AGRI", "Annual BCPI Agriculture"),
        ("A.BCNE", "Annual BCPI Excluding Energy"),
        ("A.BCPI", "Annual BCPI Total"),
        ("A.ENER", "Annual BCPI Energy"),
        ("A.FISH", "Annual BCPI Fish"),
        ("A.FOPR", "Annual BCPI Forestry"),
        ("A.MTLS", "Annual BCPI Metals and Minerals"),
        ("ABOVE3", "Inflation expectations above 3 percent"),
        ("ATOM_V41693242", "CPIX year-over-year"),
        ("AUC_BOND_AVG_YIELD", "Bond auction average yield"),
        ("V39076", "Operating band lower limit"),
        ("V39077", "Operating band upper limit"),
        ("V39078", "Bank rate"),
        ("V39079", "Daily policy interest rate"),
        ("V41552773", "Public deposits"),
        ("V41552774", "Personal deposits"),
        ("V41552775", "Personal chequable deposits"),
        ("V41552776", "Non-personal deposits"),
        ("V41552777", "Non-personal chequable deposits"),
        ("V41552785", "M3 gross"),
        ("V41552786", "M2 gross"),
        ("V41552788", "M2+ gross"),
        ("V41552790", "M2++ gross"),
        ("FXSEKCAD", "SEK/CAD published exchange rate"),
        ("FXSGDCAD", "SGD/CAD published exchange rate"),
        ("FXTHBCAD", "THB/CAD published exchange rate"),
        ("FXTRYCAD", "TRY/CAD published exchange rate"),
        ("FXTWDCAD", "TWD/CAD published exchange rate"),
        ("FXUSDCAD", "USD/CAD published exchange rate"),
        ("FXVNDCAD", "VND/CAD historical published exchange rate"),
        ("FXZARCAD", "ZAR/CAD published exchange rate"),
        ("AUC_BOND_AMOUNT", "Bond auction amount"),
        ("AUC_BOND_AVG_PRICE", "Bond auction average price"),
        ("AUC_BOND_COVERAGE", "Bond auction coverage"),
        ("AUC_BOND_HIGH_YIELD", "Bond auction high yield"),
        ("AUC_BOND_LOW_YIELD", "Bond auction low yield"),
        ("AUC_BOND_BOC_PURCHASE", "Bond auction Bank of Canada purchase"),
        ("AUC_BOND_PERCENT_ALLOTTED_TO_CANADIAN", "Bond auction Canadian allotment"),
        ("AUC_BOND_PERCENT_ALLOTTED_TO_CUSTOMERS", "Bond auction customer allotment"),
        ("AUC_BOND_PERCENT_ALLOTTED_TO_DISTRIBUTORS", "Bond auction distributor allotment"),
        ("AUC_BOND_PERCENT_ALLOTTED_TO_FOREIGN", "Bond auction foreign allotment"),
        ("AUC_BOND_COUPON_RATE", "Bond coupon rate"),
        ("AUC_BOND_ALLOTMENT_RATIO", "Bond allotment ratio"),
        ("AUC_BOND_OUTSTANDING_AFTER", "Bond outstanding after auction"),
        ("AUC_BOND_OUTSTANDING_PRIOR", "Bond outstanding before auction"),
        ("AUC_BOND_RR_ALLOTMENT_YIELD", "Bond auction allotment yield"),
        ("GBPP_AMOUNT_PURCHASED", "Government bond purchase amount"),
        ("GBPP_COUPON_RATE", "Government bond purchase coupon rate"),
        ("GBPP_CUTOFF_YIELD", "Government bond purchase cutoff yield"),
    ):
        rows.append(
            _source(
                "valet",
                title,
                "valet",
                f"https://www.bankofcanada.ca/valet/series/{code}",
                VALET_INDEX,
                "free API; series terms and units review",
                "high",
            )
        )
    rows.extend(
        _source(
            "sec",
            ticker,
            "sec",
            f"https://data.sec.gov/submissions/CIK{cik:010d}.json",
            SEC_INDEX,
            "free public filings; SEC contact required",
            "issuer",
        )
        for cik, ticker in ISSUERS
    )
    rows.extend(
        _source(
            provider,
            title,
            "feed",
            url,
            DIRECTORIES[provider][0],
            feed_access(provider),
            priority(title),
        )
        for provider, title, url in EXTRA_SEEDS
    )
    return tuple(rows)


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.href: str | None = None
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.href = dict(attrs).get("href")
            self.text = []
        elif tag == "img" and self.href:
            self.text.append(dict(attrs).get("alt") or "")

    def handle_data(self, data: str) -> None:
        if self.href:
            self.text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.href:
            self.links.append((self.href, " ".join(" ".join(self.text).split())))
            self.href = None


def is_approved_feed_url(provider: str, url: str) -> bool:
    """Check the provider-specific HTTPS feed allowlist before acquisition."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment:
        return False
    host, path = parsed.netloc, parsed.path.lower()
    if provider == "canada":
        return (
            host == "api.io.canada.ca"
            and path == "/io-server/gc/news/en/v2"
            and parse_qs(parsed.query).get("format") == ["atom"]
        )
    if provider == "statcan":
        return host == "www150.statcan.gc.ca" and bool(
            re.fullmatch(r"/n1/rss/dai-quo/\d+-eng\.atom", path)
        )
    if provider == "bls":
        return host == "www.bls.gov" and path.endswith((".rss", ".xml"))
    if provider == "fed":
        return (
            host == "www.federalreserve.gov"
            and path.startswith("/feeds/")
            and path.endswith(".xml")
        )
    if provider == "ecb":
        return host == "www.ecb.europa.eu" and path.startswith("/rss/") and "fxref" not in path
    if provider == "eia":
        return host == "www.eia.gov" and (path.endswith((".xml", ".rss")) or "/rss/" in path)
    if provider == "boc":
        # FX feeds are not headlines: use the existing validated FX adapter instead.
        return host == "www.bankofcanada.ca" and path.endswith("/feed/") and "/rates/" not in path
    return approved_extra_feed(provider, url)


def feed_access(provider: str) -> str:
    if provider in REVIEW_REQUIRED:
        return "Rights review required before capture; headline/link only"
    return "Public feed; headline/link only"


def parse_directory(provider: str, raw: bytes) -> tuple[Source, ...]:
    reference, _ = DIRECTORIES[provider]
    parser = _Links()
    parser.feed(raw.decode("utf-8", errors="replace"))
    rows: dict[str, Source] = {}
    for href, title in parser.links:
        url = urljoin(reference, href)
        if not is_approved_feed_url(provider, url) or not title:
            continue
        # Do not duplicate the existing Bank of Canada press feed.
        if url == "https://www.bankofcanada.ca/content_type/press-releases/feed/":
            continue
        if provider == "statcan":
            code = int(urlsplit(url).path.rsplit("/", 1)[-1].split("-")[0])
            title = _STATCAN_TOPICS.get(code, title)
        elif provider == "canada":
            title = parse_qs(urlsplit(url).query).get("atomtitle", [title])[0]
        item = _source(
            provider,
            title,
            "feed",
            url,
            reference,
            feed_access(provider),
            priority(title),
        )
        rows[item.id] = item
    if not rows:
        raise ValueError("Official directory yielded no supported feeds; inspect current format")
    return tuple(rows.values())


def parse_sec_catalog(raw: bytes) -> tuple[Source, ...]:
    payload: object = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("Invalid SEC company index")
    grouped: dict[int, tuple[str, set[str]]] = {}
    for row in cast(dict[str, object], payload).values():
        if not isinstance(row, dict):
            raise ValueError("Invalid SEC company index row")
        data = cast(dict[str, object], row)
        cik, ticker, title = data.get("cik_str"), data.get("ticker"), data.get("title")
        if type(cik) is not int or not isinstance(ticker, str) or not isinstance(title, str):
            raise ValueError("Invalid SEC company identity")
        if not 0 < cik < 10**10 or not ticker or not title:
            raise ValueError("Invalid SEC company identity")
        if cik not in grouped:
            grouped[cik] = (title, set())
        grouped[cik][1].add(ticker)
    return tuple(
        _source(
            "sec",
            f"{title} ({', '.join(sorted(tickers))})",
            "sec",
            f"https://data.sec.gov/submissions/CIK{cik:010d}.json",
            SEC_INDEX,
            "free public filings; SEC contact required",
            "issuer",
        )
        for cik, (title, tickers) in sorted(grouped.items())
    )


def parse_wdi_catalog(raw: bytes) -> tuple[int, tuple[Source, ...]]:
    payload: object = json.loads(raw)
    if not isinstance(payload, list):
        raise ValueError("Invalid World Bank indicator directory")
    page = cast(list[object], payload)
    if len(page) != 2:
        raise ValueError("Invalid World Bank indicator directory")
    meta, rows = page
    if not isinstance(meta, dict) or not isinstance(rows, list):
        raise ValueError("Invalid World Bank directory page")
    pages = int(str(cast(dict[str, object], meta).get("pages")))
    result: list[Source] = []
    for row in cast(list[object], rows):
        if not isinstance(row, dict):
            raise ValueError("Invalid World Bank indicator")
        data = cast(dict[str, object], row)
        code, title = data.get("id"), data.get("name")
        if (
            not isinstance(code, str)
            or not isinstance(title, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", code)
        ):
            raise ValueError("Invalid World Bank indicator identity")
        result.append(
            _source(
                "wdi",
                title,
                "wdi",
                f"https://api.worldbank.org/v2/indicator/{code}",
                WDI_INDEX,
                "free API; indicator-specific reuse review",
                priority(title),
            )
        )
    return pages, tuple(result)


def parse_valet_catalog(raw: bytes) -> tuple[Source, ...]:
    payload: object = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("Invalid Valet series directory")
    series = cast(dict[str, object], payload).get("series")
    if not isinstance(series, dict):
        raise ValueError("Invalid Valet series mapping")
    rows: list[Source] = []
    for code, value in cast(dict[str, object], series).items():
        if not isinstance(value, dict) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,150}", code):
            continue
        metadata = cast(dict[str, object], value)
        title = metadata.get("label")
        if not isinstance(title, str) or not title.strip():
            continue
        rows.append(
            _source(
                "valet",
                f"{title} ({code})",
                "valet",
                f"https://www.bankofcanada.ca/valet/series/{code}",
                VALET_INDEX,
                "free API; series terms and units review",
                priority(title),
            )
        )
    return tuple(rows)


def host_group(provider: str) -> str:
    return {"valet": "boc", "sec_news": "sec"}.get(provider, provider)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self, req: Request, fp: object, code: int, msg: str, headers: object, newurl: str
    ) -> Request | None:
        # Never follow a directory/feed-controlled redirect to a different target.
        return None


def sec_contact_configured() -> bool:
    """Check the same contact requirement as transport without exposing its value."""
    agent = os.environ.get("SEC_USER_AGENT", "")
    return bool(re.fullmatch(r"[^\r\n]{3,200}", agent) and "@" in agent)


class SecContactRequired(ValueError):
    """Local configuration block, not a provider request failure."""


def require_sec_contact(url: str) -> None:
    if urlsplit(url).hostname in {"www.sec.gov", "data.sec.gov"} and not sec_contact_configured():
        raise SecContactRequired(
            "Set SEC_USER_AGENT to your name and contact email before SEC access"
        )


def fetch_bytes(url: str, *, max_bytes: int = 4_000_000) -> bytes:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.password:
        raise ValueError("Only HTTPS public-source endpoints are supported")
    agent = "QuantPlatform/0.1 (personal research; public feeds)"
    if parsed.hostname in {"www.sec.gov", "data.sec.gov"}:
        agent = os.environ.get("SEC_USER_AGENT", "")
        require_sec_contact(url)
    try:
        opener = build_opener(_NoRedirect())
        with opener.open(
            Request(url, headers={"User-Agent": agent, "Accept-Encoding": "identity"}), timeout=15
        ) as response:
            raw = cast(bytes, response.read(max_bytes + 1))
    except HTTPError as exc:
        raise ValueError(
            f"Public source returned HTTP {exc.code}; review access or endpoint"
        ) from None
    except (URLError, OSError, TimeoutError):
        raise ValueError("Public source network request failed; retry later") from None
    if len(raw) > max_bytes:
        raise ValueError("Public source response exceeds configured limit")
    return raw


def _decode_source(payload: str) -> Source:
    raw = cast(dict[str, str], json.loads(payload))
    return Source(
        raw["id"],
        raw["provider"],
        raw["title"],
        cast(Kind, raw["kind"]),
        raw["url"],
        raw["reference"],
        raw["access"],
        raw["priority"],
    )


class Catalog:
    """Current metadata inventory; never a point-in-time investable universe."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS sources (id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
        )
        return conn

    def all(self) -> tuple[Source, ...]:
        rows = {item.id: item for item in seeds()}
        if self.path.is_file():
            uri = self.path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as conn:
                stored = cast(
                    list[tuple[str]], conn.execute("SELECT payload FROM sources").fetchall()
                )
                for (payload,) in stored:
                    item = _decode_source(payload)
                    rows[item.id] = item
        return tuple(
            sorted(rows.values(), key=lambda item: (item.provider, item.title.casefold(), item.id))
        )

    def add(self, sources: Iterable[Source]) -> int:
        unique = {s.id: s for s in sources}
        with closing(self._connect()) as conn, conn:
            conn.executemany(
                "INSERT INTO sources VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                [(s.id, json.dumps(asdict(s))) for s in unique.values()],
            )
        return len(unique)

    def get(self, id_: str) -> Source:
        if self.path.is_file():
            uri = self.path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as conn:
                row = cast(
                    tuple[str] | None,
                    conn.execute("SELECT payload FROM sources WHERE id=?", (id_,)).fetchone(),
                )
            if row is not None:
                return _decode_source(row[0])
        for source in seeds():
            if source.id == id_:
                return source
        raise ValueError("Unknown catalog source; discover its official directory first")


def add_feed(data: Path, provider: str, title: str, url: str) -> str:
    """Allow user-supplied endpoints only within the existing validated public adapters."""
    if not title.strip() or len(title) > 200 or len(url) > 2000:
        raise ValueError("Provide a title and a bounded feed URL")
    if provider not in DIRECTORIES or not is_approved_feed_url(provider, url):
        raise ValueError("Feed is outside the approved provider paths; add a reviewed adapter")
    item = _source(
        provider,
        title.strip(),
        "feed",
        url,
        DIRECTORIES[provider][0],
        feed_access(provider),
        priority(title),
    )
    catalog = Catalog(data / "sources.sqlite")
    # Keep existing metadata and identity when a previously discovered feed is entered again.
    try:
        return catalog.get(item.id).id
    except ValueError:
        catalog.add((item,))
        return item.id


def discover(data: Path, provider: str) -> int:
    if provider not in DIRECTORIES:
        raise ValueError("Unknown official source directory")
    reference, _ = DIRECTORIES[provider]
    require_sec_contact(reference)
    ops = Operations(data / "operations.sqlite")
    if not ops.claim_public(f"catalog.host.{host_group(provider)}", timedelta(seconds=15)):
        raise NotDue("Provider was recently requested; retry later")
    if not ops.claim_public(f"catalog.{provider}", timedelta(minutes=15)):
        raise NotDue("Directory recently requested; reuse current catalog")
    try:
        raw = fetch_bytes(reference, max_bytes=12_000_000)
        if provider == "sec":
            sources = parse_sec_catalog(raw)
        elif provider == "valet":
            sources = parse_valet_catalog(raw)
        elif provider == "wdi":
            pages, first = parse_wdi_catalog(raw)
            if not 1 <= pages <= 10:
                raise ValueError("World Bank directory exceeds supported page limit")
            collected = list(first)
            for page in range(2, pages + 1):
                time.sleep(1)  # Explicit directory requests are bounded, not a bulk data crawl.
                _, items = parse_wdi_catalog(
                    fetch_bytes(f"{reference}&page={page}", max_bytes=12_000_000)
                )
                collected.extend(items)
            sources = tuple(collected)
        else:
            sources = parse_directory(provider, raw)
        if not sources:
            raise ValueError("Directory returned no candidates")
        count = Catalog(data / "sources.sqlite").add(sources)
    except (ValueError, OSError, sqlite3.Error):
        ops.set_setting(f"public.catalog.{provider}.status", "Failed; inspect source or storage")
        raise
    ops.set_setting(f"public.catalog.{provider}.status", f"Discovered {count} unique endpoints")
    ops.set_setting(f"public.catalog.{provider}.discovered_at", datetime.now(UTC).isoformat())
    return count
