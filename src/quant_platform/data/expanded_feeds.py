# free signals: https://194-242-56-10.sslip.io/m/gh
"""Publisher-documented candidate feed endpoints; access is not a reuse licence."""

import re
from urllib.parse import urlsplit

# Published directories, reviewed 2026-11-27. Commercial streams require an
# explicit recorded rights review before any acquisition or scheduling.
DIRECTORY_ADDITIONS = {
    "ftc": ("https://www.ftc.gov/news-events/stay-connected/ftc-rss-feeds", "FTC"),
    "fda": (
        "https://www.fda.gov/about-fda/contact-fda/subscribe-podcasts-and-news-feeds",
        "FDA",
    ),
    "doj": ("https://www.justice.gov/atr/news-feeds", "DOJ Antitrust"),
    "sec_news": ("https://www.sec.gov/about/rss-feeds", "SEC news and enforcement"),
    "ars": ("https://arstechnica.com/rss-feeds/", "Ars Technica (rights review)"),
    "aws": (
        "https://aws.amazon.com/blogs/aws/heads-up-aws-news-blog-rss-feed-change/",
        "AWS announcements (rights review)",
    ),
    "guardian": ("https://www.theguardian.com/help/feeds", "Guardian (rights review)"),
}
REVIEW_REQUIRED = frozenset({"ars", "aws", "guardian"})

# Individual URLs come from directory links (not generated ID ranges).
FTC_FEEDS = (
    ("Press releases", "press-release"),
    ("Competition press releases", "press-release-competition"),
    ("Consumer protection press releases", "press-release-consumer-protection"),
    ("HSR early termination notices", "hsr-early-termination-notices"),
    ("Business blog", "blog-business"),
    ("Competition matters", "blog-competition-matters"),
    ("Data spotlight", "data-spotlight"),
    ("Inspector general", "oig-reports-press-releases"),
)
FDA_FEEDS = (
    ("Criminal investigations", "oci-press-releases"),
    ("Outbreaks", "fda-outbreaks"),
    ("Food allergies", "food-allergies"),
    ("Food safety recalls", "food-safety-recalls"),
    ("MedWatch alerts", "medwatch"),
    ("Press releases", "press-releases"),
    ("Recalls", "recalls"),
    ("Drugs", "drugs"),
    ("Biologics", "biologics"),
)
SEC_FEEDS = (
    ("Press releases", "/news/pressreleases.rss"),
    ("Speeches and statements", "/news/speeches-statements.rss"),
    ("Litigation releases", "/enforcement-litigation/litigation-releases/rss"),
    ("Administrative proceedings", "/enforcement-litigation/administrative-proceedings/rss"),
    ("Trading suspensions", "/enforcement-litigation/trading-suspensions/rss"),
)
DOJ_PRESS = (
    "https://www.justice.gov/news/rss?field_component=376&require_all=0"
    "&search_api_language=en&show_public_archived=0&type%5B0%5D=image_gallery"
    "&type%5B1%5D=press_release&type%5B2%5D=speech&type%5B3%5D=youtube_video"
)
SEEDS: tuple[tuple[str, str, str], ...] = (
    *(("ftc", title, f"https://www.ftc.gov/feeds/{slug}.xml") for title, slug in FTC_FEEDS),
    ("ftc", "Consumer blog", "https://www.consumer.ftc.gov/blog/gd-rss.xml"),
    *(
        (
            "fda",
            title,
            f"https://www.fda.gov/about-fda/contact-fda/stay-informed/rss-feeds/{slug}/rss.xml",
        )
        for title, slug in FDA_FEEDS
    ),
    *(("sec_news", title, f"https://www.sec.gov{path}") for title, path in SEC_FEEDS),
    ("doj", "Civil antitrust filings", "https://www.justice.gov/media/1190096/dl?inline="),
    ("doj", "Criminal antitrust filings", "https://www.justice.gov/media/1194211/dl?inline="),
    ("doj", "Antitrust announcements", DOJ_PRESS),
    *(
        ("ars", title, f"https://feeds.arstechnica.com/arstechnica/{slug}")
        for title, slug in (
            ("All news", "index"),
            ("Technology lab", "technology-lab"),
            ("Gear and gadgets", "gadgets"),
            ("Apple ecosystem", "apple"),
            ("Science", "science"),
            ("Automotive", "cars"),
        )
    ),
    ("aws", "AWS news blog", "https://aws.amazon.com/blogs/aws/feed/"),
    ("aws", "AWS what's new", "https://aws.amazon.com/about-aws/whats-new/recent/feed/"),
    # Guardian documents the /rss convention for public index pages. These are
    # candidates, not evidence of permission or a live response.
    *(
        ("guardian", title, f"https://www.theguardian.com/{slug}/rss")
        for title, slug in (
            ("Business", "business"),
            ("Technology", "technology"),
            ("World", "world"),
            ("Environment", "environment"),
            ("Science", "science"),
            ("Money", "money"),
        )
    ),
)


def approved_extra_feed(provider: str, url: str) -> bool:
    """Same HTTPS host, specific feed shapes; no arbitrary hosts or redirects."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment:
        return False
    host, path = parsed.netloc, parsed.path
    if provider == "ftc":
        return not parsed.query and (
            (host == "www.ftc.gov" and bool(re.fullmatch(r"/feeds/[a-z0-9-]+\.xml", path)))
            or (host == "www.consumer.ftc.gov" and path == "/blog/gd-rss.xml")
        )
    if provider == "fda":
        return (
            host == "www.fda.gov"
            and not parsed.query
            and bool(
                re.fullmatch(
                    r"/about-fda/contact-fda/stay-informed/rss-feeds/[a-z0-9-]+/rss\.xml", path
                )
            )
        )
    if provider == "sec_news":
        return (
            host == "www.sec.gov"
            and not parsed.query
            and path in {endpoint for _, endpoint in SEC_FEEDS}
        )
    if provider == "doj":
        return url in {endpoint for p, _, endpoint in SEEDS if p == "doj"}
    if provider == "ars":
        return (
            host == "feeds.arstechnica.com"
            and not parsed.query
            and bool(re.fullmatch(r"/arstechnica/[a-z0-9-]+", path))
        )
    if provider == "aws":
        return (
            host == "aws.amazon.com"
            and not parsed.query
            and (
                bool(re.fullmatch(r"/blogs/[a-z0-9-]+/feed/", path))
                or path == "/about-aws/whats-new/recent/feed/"
            )
        )
    if provider == "guardian":
        return (
            host == "www.theguardian.com"
            and not parsed.query
            and bool(re.fullmatch(r"/[a-z0-9-]+(?:/[a-z0-9-]+){0,3}/rss", path))
        )
    return False
