"""Official Bank of Canada press headlines; no automated article fetching."""

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import NAMESPACE_URL, uuid5
from xml.etree import ElementTree

from quant_platform.information import Information, InformationStore

FEED = "https://www.bankofcanada.ca/content_type/press-releases/feed/"


def parse_feed(raw: bytes, received: datetime) -> list[Information]:
    if len(raw) > 1_000_000:
        raise ValueError("Press feed is oversized")
    try:
        text = raw.decode("utf-8-sig")
        if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
            raise ValueError("Unsupported XML declarations")
        root = ElementTree.fromstring(text)
        items = root.findall("./channel/item")
        if not items or len(items) > 100:
            raise ValueError("Invalid feed item count")
        events: list[Information] = []
        for item in items:
            title = (item.findtext("title") or "").strip()
            url = (item.findtext("link") or "").strip()
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.hostname != "www.bankofcanada.ca":
                raise ValueError("Unexpected press release URL")
            published_text = item.findtext("pubDate")
            published = parsedate_to_datetime(published_text) if published_text else None
            identity = f"{url}\n{title}\n{published.isoformat() if published else ''}"
            events.append(
                Information(
                    uuid5(NAMESPACE_URL, identity),
                    "Bank of Canada press releases",
                    title,
                    url,
                    "",
                    published,
                    received,
                    (),
                    "routine",
                )
            )
        return events
    except (ElementTree.ParseError, ValueError, TypeError, OverflowError):
        raise ValueError("Invalid Bank of Canada RSS content; no headlines imported") from None


def fetch_press(data: Path) -> int:
    try:
        with urlopen(
            Request(FEED, headers={"Accept": "application/rss+xml, application/xml, text/xml"}),
            timeout=15,
        ) as response:
            raw: bytes = response.read(1_000_001)
    except HTTPError as exc:
        raise ValueError(f"Bank of Canada press endpoint returned HTTP {exc.code}") from None
    except (URLError, OSError):
        raise ValueError("Bank of Canada press network request failed; retry later") from None
    # Preserve headline/link and publication/availability, not copied article text.
    events = parse_feed(raw, datetime.now(UTC))
    return InformationStore(data / "information.sqlite").append(events)
