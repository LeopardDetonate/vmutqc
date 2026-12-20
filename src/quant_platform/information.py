# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Append-only information intake, with explicit evidence and listing relevance."""

import json
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit
from uuid import UUID

from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import utc_timestamp

Priority = Literal["routine", "material", "urgent"]


@dataclass(frozen=True, slots=True)
class Information:
    id: UUID
    source: str
    title: str
    url: str
    notes: str
    published_at: datetime | None
    available_at: datetime
    listings: tuple[ListingId, ...]
    priority: Priority
    reported_byline: str = ""

    def __post_init__(self) -> None:
        known = utc_timestamp(self.available_at)
        object.__setattr__(self, "available_at", known)
        if self.published_at is not None:
            published = utc_timestamp(self.published_at)
            if published > known:
                raise ValueError("Publication time cannot follow availability")
            object.__setattr__(self, "published_at", published)
        if not self.source.strip() or not self.title.strip() or len(self.source) > 100:
            raise ValueError("Source and title are required")
        if (
            len(self.title) > 500
            or len(self.notes) > 5000
            or len(self.url) > 2000
            or len(self.reported_byline) > 200
        ):
            raise ValueError("Information fields exceed length limits")
        if self.url:
            url = urlsplit(self.url)
            if (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or url.username is not None
                or url.password is not None
            ):
                raise ValueError("Source URL must be an HTTP(S) link without credentials")
        if len(set(self.listings)) != len(self.listings) or len(self.listings) > 100:
            raise ValueError("Use distinct listing IDs, at most 100")
        if self.priority not in ("routine", "material", "urgent"):
            raise ValueError("Unknown information priority")

    def payload(self) -> dict[str, object]:
        result: dict[str, object] = {
            "source": self.source,
            "title": self.title,
            "url": self.url,
            "notes": self.notes,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "listings": [str(id_) for id_ in self.listings],
            "priority": self.priority,
        }
        if self.reported_byline:
            result["reported_byline"] = self.reported_byline
        return result


@dataclass(frozen=True, slots=True)
class EvidenceReview:
    id: UUID
    information_id: UUID
    previous_id: UUID | None
    listings: tuple[ListingId, ...]
    priority: Priority
    note: str

    def __post_init__(self) -> None:
        if len(self.listings) > 100 or len(set(self.listings)) != len(self.listings):
            raise ValueError("Use distinct listing IDs, at most 100")
        if self.priority not in ("routine", "material", "urgent") or len(self.note) > 5000:
            raise ValueError("Invalid review priority or note")


def require_linked_evidence(
    conn: sqlite3.Connection,
    id_: UUID,
    cutoff: str,
    listings: tuple[ListingId, ...],
    *,
    not_before: str = "",
) -> None:
    """Validate the original receipt and effective company links inside a transaction."""
    row = conn.execute(
        "SELECT 1 FROM information i, json_each(coalesce((SELECT "
        "json_extract(r.payload, '$.listings') FROM information_reviews r "
        "WHERE r.information_id=i.id AND r.available_at<=? "
        "ORDER BY r.available_at DESC, r.seq DESC LIMIT 1), "
        "json_extract(i.payload, '$.listings'))) linked "
        "WHERE i.id=? AND i.available_at BETWEEN ? AND ? "
        "AND linked.value IN (SELECT value FROM json_each(?)) LIMIT 1",
        (cutoff, str(id_), not_before, cutoff, json.dumps([str(x) for x in listings])),
    ).fetchone()
    if row is None:
        raise ValueError("Evidence is missing, not known within the required period or unlinked")


class InformationStore:
    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path.resolve()
        self.read_only = read_only
        if not read_only:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with closing(self._connect()) as conn, conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS information (
                    id TEXT PRIMARY KEY, available_at TEXT NOT NULL, payload TEXT NOT NULL)""")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS information_known ON information(available_at)"
                )

                conn.execute("""CREATE TABLE IF NOT EXISTS information_reviews (
                    seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
                    information_id TEXT NOT NULL REFERENCES information(id),
                    available_at TEXT NOT NULL, payload TEXT NOT NULL)""")
                conn.execute("""CREATE INDEX IF NOT EXISTS reviews_known
                    ON information_reviews(information_id, available_at, seq)""")

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            return sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        return sqlite3.connect(self.path)

    def append(
        self,
        items: Iterable[Information],
        *,
        catalog_source: str | None = None,
        routed_listing: ListingId | None = None,
        candidate_matches: dict[UUID, dict[str, list[str]]] | None = None,
    ) -> int:
        count = 0
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for item in items:
                original = item.payload()
                row = cast(
                    tuple[str] | None,
                    conn.execute(
                        "SELECT payload FROM information WHERE id=?", (str(item.id),)
                    ).fetchone(),
                )
                if row is not None:
                    previous = cast(dict[str, object], json.loads(row[0]))
                    previous.pop("catalog_source_id", None)
                    previous.pop("candidate_companies", None)
                    if "original_listings" in previous:
                        previous["listings"] = previous.pop("original_listings")
                    if previous != original:
                        raise ValueError("Information ID already exists with different evidence")
                    continue
                if catalog_source is not None:
                    original["catalog_source_id"] = catalog_source
                    matches = (candidate_matches or {}).get(item.id)
                    if matches:
                        original["candidate_companies"] = matches
                    if routed_listing is not None and not item.listings:
                        original["original_listings"] = original["listings"]
                        original["listings"] = [str(routed_listing)]
                payload = json.dumps(original, sort_keys=True)
                conn.execute(
                    "INSERT INTO information VALUES (?, ?, ?)",
                    (
                        str(item.id),
                        item.available_at.isoformat(timespec="microseconds"),
                        payload,
                    ),
                )
                count += 1
        return count

    def review(self, review: EvidenceReview) -> int:
        """Append a manual assessment; original evidence and earlier reviews remain unchanged."""
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            item = cast(
                tuple[str] | None,
                conn.execute(
                    "SELECT available_at FROM information WHERE id=?", (str(review.information_id),)
                ).fetchone(),
            )
            if item is None:
                raise ValueError("Unknown evidence ID")
            known = datetime.now(UTC).isoformat(timespec="microseconds")
            payload: dict[str, object] = {
                "review_id": str(review.id),
                "reviewed_at": known,
                "previous_review_id": str(review.previous_id) if review.previous_id else None,
                "listings": [str(id_) for id_ in review.listings],
                "priority": review.priority,
                "review_note": review.note,
            }
            existing = cast(
                tuple[str, str] | None,
                conn.execute(
                    "SELECT information_id, payload FROM information_reviews WHERE id=?",
                    (str(review.id),),
                ).fetchone(),
            )
            if existing is not None:
                old = cast(dict[str, object], json.loads(existing[1]))
                payload["reviewed_at"] = old["reviewed_at"]
                if existing[0] != str(review.information_id) or payload != old:
                    raise ValueError("Conflicting review ID")
                return 0
            latest = cast(
                tuple[str, str] | None,
                conn.execute(
                    "SELECT id, available_at FROM information_reviews WHERE information_id=? "
                    "ORDER BY available_at DESC, seq DESC LIMIT 1",
                    (str(review.information_id),),
                ).fetchone(),
            )
            previous = str(review.previous_id) if review.previous_id else None
            if previous != (latest[0] if latest else None):
                raise ValueError("Evidence review changed; refresh before editing")
            if known < item[0] or (latest is not None and known < latest[1]):
                raise ValueError("Review clock precedes existing evidence")
            conn.execute(
                "INSERT INTO information_reviews(id, information_id, available_at, payload) "
                "VALUES (?, ?, ?, ?)",
                (str(review.id), str(review.information_id), known, json.dumps(payload)),
            )
            return 1

    def references(self, ids: tuple[ListingId, ...]) -> bool:
        """Check original and all historical assessment links before registry repair."""
        with closing(self._connect()) as conn:
            for table in ("information", "information_reviews"):
                if (
                    conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                    ).fetchone()
                    is None
                ):
                    continue
                if (
                    conn.execute(
                        f"SELECT 1 FROM {table}, json_each(payload, '$.listings') "
                        "WHERE value IN (SELECT value FROM json_each(?)) LIMIT 1",
                        (json.dumps([str(id_) for id_ in ids]),),
                    ).fetchone()
                    is not None
                ):
                    return True
        return False

    def recent(self, as_of: datetime, limit: int = 200) -> list[dict[str, object]]:
        items, _ = self.search(as_of, limit=limit)
        return items

    def search(
        self,
        as_of: datetime,
        *,
        query: str = "",
        priority: Priority | None = None,
        listing_ids: tuple[ListingId, ...] | None = None,
        unlinked: bool = False,
        reviewed: bool | None = None,
        offset: int = 0,
        limit: int = 200,
    ) -> tuple[list[dict[str, object]], bool]:
        """Filter before pagination; an empty listing selection matches nothing."""
        if not 1 <= limit <= 1000 or not 0 <= offset <= 10_000_000 or len(query) > 500:
            raise ValueError("Invalid evidence search bounds")
        conditions = ["available_at<=?"]
        params: list[str | int] = [utc_timestamp(as_of).isoformat(timespec="microseconds")]
        if query.strip():
            conditions.append(
                "instr(casefold(json_extract(payload, '$.source') || ' ' || "
                "json_extract(payload, '$.title') || ' ' || "
                "json_extract(payload, '$.notes') || ' ' || "
                "coalesce(json_extract(payload, '$.review_note'), '') || ' ' || "
                "coalesce(json_extract(payload, '$.reported_byline'), '') || ' ' || "
                "coalesce(json_extract(payload, '$.candidate_companies'), '')), ?) > 0"
            )
            params.append(query.strip().casefold())
        if priority is not None:
            conditions.append("json_extract(payload, '$.priority') = ?")
            params.append(priority)
        if reviewed is not None:
            conditions.append(
                "json_extract(payload, '$.review_id') IS NOT NULL"
                if reviewed
                else "json_extract(payload, '$.review_id') IS NULL"
            )
        if unlinked:
            conditions.append("json_array_length(payload, '$.listings') = 0")
        if listing_ids is not None:
            conditions.append(
                "EXISTS (SELECT 1 FROM json_each(payload, '$.listings') AS linked "
                "WHERE linked.value IN (SELECT value FROM json_each(?)))"
            )
            params.append(json.dumps([str(id_) for id_ in listing_ids]))
        params.extend((limit + 1, offset))
        with closing(self._connect()) as conn:
            conn.create_function("casefold", 1, str.casefold, deterministic=True)
            # Older databases are inspected without creating the new review table.
            source = "information"
            prefix = ""
            if (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='information_reviews'"
                ).fetchone()
                is not None
            ):
                prefix = """WITH effective AS (
                    SELECT i.id, i.available_at, json_patch(i.payload, coalesce((
                        SELECT r.payload FROM information_reviews r
                        WHERE r.information_id=i.id AND r.available_at<=?
                        ORDER BY r.available_at DESC, r.seq DESC LIMIT 1
                    ), '{}')) AS payload FROM information i WHERE i.available_at<=?
                ) """
                source = "effective"
                params = [params[0], params[0], *params]
            rows = cast(
                list[tuple[str, str, str]],
                conn.execute(
                    prefix
                    + f"SELECT id, available_at, payload FROM {source} WHERE "
                    + " AND ".join(conditions)
                    + " ORDER BY available_at DESC, id DESC LIMIT ? OFFSET ?",
                    params,
                ).fetchall(),
            )
        return [
            dict(cast(dict[str, object], json.loads(payload)), id=id_, available_at=known)
            for id_, known, payload in rows[:limit]
        ], len(rows) > limit
