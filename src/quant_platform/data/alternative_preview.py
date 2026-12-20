# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Transient public-topic and public-author previews; no private portfolio input."""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlencode, urlsplit

from quant_platform.data.catalog_intake import parse_headlines
from quant_platform.data.source_catalog import Source, fetch_bytes
from quant_platform.operations import NotDue, Operations

Preview = Literal["gdelt", "bluesky", "bluesky_author", "hackernews"]
# Fixed public topics, not positions or private research queries.
TOPICS = {
    "inflation": "inflation",
    "rates": '"interest rates"',
    "trade": '"international trade"',
    "energy": '"oil prices"',
    "technology": '"semiconductor industry"',
    "growth": '"economic growth"',
    "labour": '"labour market"',
    "credit": '"credit spreads"',
    "consumer": '"consumer spending"',
    "competition": '"market share"',
    "customer": '"customer satisfaction"',
    "supply": '"supply chain"',
    "cloud": '"cloud computing"',
    "health": '"drug approvals"',
    "regulation": '"antitrust regulation"',
    "earnings": '"earnings guidance"',
}
_DID = re.compile(r"did:plc:[a-z2-7]{24}")


def parse_preview(provider: Preview, raw: bytes, *, actor: str = "") -> list[dict[str, str]]:
    if provider == "hackernews":
        source = Source(
            "hn-preview",
            "hackernews",
            "Front page",
            "feed",
            "https://news.ycombinator.com/rss",
            "https://news.ycombinator.com/",
            "transient preview",
            "review",
        )
        rows, _ = parse_headlines(source, raw, datetime.now(UTC))
        return [
            {"title": row.title, "url": row.url, "provider_seen": "", "author": row.reported_byline}
            for row in rows[:50]
        ]
    payload: object = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("Invalid public preview response")
    key = {"gdelt": "articles", "bluesky": "posts", "bluesky_author": "feed"}[provider]
    values = cast(dict[str, object], payload).get(key)
    if not isinstance(values, list):
        raise ValueError("Invalid or empty public preview response")
    output: list[dict[str, str]] = []
    for item in cast(list[object], values)[:50]:
        if not isinstance(item, dict):
            continue
        row = cast(dict[str, object], item)
        if provider == "bluesky_author":
            if row.get("reason") is not None:  # Do not credit reposts to the account.
                continue
            post = row.get("post")
            if not isinstance(post, dict):
                continue
            row = cast(dict[str, object], post)
        identity = ""
        if provider == "gdelt":
            title, link = row.get("title"), row.get("url")
            stamp = str(row.get("seendate", ""))
        else:
            # No post text retained. Verify provider-reported DID matches post URI.
            uri, author = row.get("uri"), row.get("author")
            if not isinstance(uri, str) or not isinstance(author, dict):
                continue
            account = cast(dict[str, object], author)
            parts = uri.removeprefix("at://").split("/")
            if (
                not uri.startswith("at://")
                or len(parts) != 3
                or parts[1] != "app.bsky.feed.post"
                or not re.fullmatch(r"did:[A-Za-z0-9.:%_-]+", parts[0])
                or not re.fullmatch(r"[A-Za-z0-9._~-]+", parts[2])
                or account.get("did") not in (None, parts[0])
                or (
                    provider == "bluesky_author"
                    and (
                        not _DID.fullmatch(actor)
                        or parts[0] != actor
                        or account.get("did") != actor
                    )
                )
            ):
                continue
            identity = parts[0]
            title = str(account.get("handle", "Public post"))
            link = f"https://bsky.app/profile/{identity}/post/{parts[2]}"
            stamp = str(row.get("indexedAt", ""))
        if not isinstance(title, str) or not isinstance(link, str) or len(link) > 2000:
            continue
        try:
            parsed = urlsplit(link)
        except ValueError:
            continue
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            continue
        output.append(
            {"title": title[:500], "url": link, "provider_seen": stamp[:100], "author": identity}
        )
    return output


def preview(data: Path, provider: Preview, topic: str, *, actor: str = "") -> dict[str, object]:
    if provider in ("gdelt", "bluesky") and topic not in TOPICS:
        raise ValueError("Choose a fixed public topic")
    if provider == "bluesky_author" and not _DID.fullmatch(actor):
        raise ValueError("Enter a public Bluesky did:plc identifier, not a handle or private query")
    ops = Operations(data / "operations.sqlite")
    group = "bluesky" if provider == "bluesky_author" else provider
    if not ops.claim_public(f"preview.{group}", timedelta(minutes=5)):
        raise NotDue("Public preview recently requested; wait five minutes")
    if provider == "gdelt":
        params = {
            "query": TOPICS[topic],
            "mode": "ArtList",
            "format": "json",
            "maxrecords": "50",
            "timespan": "24h",
        }
        url = f"https://api.gdeltproject.org/api/v2/doc/doc?{urlencode(params)}"
    elif provider == "bluesky":
        params = {"q": TOPICS[topic].replace('"', ""), "limit": "50", "sort": "latest"}
        url = f"https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts?{urlencode(params)}"
    elif provider == "bluesky_author":
        params = {"actor": actor, "limit": "50", "filter": "posts_no_replies"}
        url = f"https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed?{urlencode(params)}"
    else:
        url = "https://news.ycombinator.com/rss"
    try:
        rows = parse_preview(provider, fetch_bytes(url), actor=actor)
    except (ValueError, OSError, TypeError):
        ops.set_setting(
            f"public.preview.{provider}.status", "Preview failed; verify provider access"
        )
        raise ValueError("Public preview unavailable; verify access or retry later") from None
    ops.set_setting(f"public.preview.{provider}.status", "Transient preview retrieved")
    return {
        "provider": provider,
        "topic": topic,
        "retrieved_at": datetime.now(UTC).isoformat(),
        "items": rows,
    }
