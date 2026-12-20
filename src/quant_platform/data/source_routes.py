"""Explicit publisher-stream routing; no inference of company or author identity."""

import json
from pathlib import Path
from typing import cast
from uuid import UUID

from quant_platform.data.registry import Registry
from quant_platform.data.source_catalog import Catalog
from quant_platform.data.source_permissions import capture_allowed
from quant_platform.domain.instruments import AssetClass, ListingId
from quant_platform.operations import Operations

PREFIX = "intelligence.route."


def routes(settings: dict[str, str]) -> dict[str, tuple[ListingId | None, bool]]:
    result: dict[str, tuple[ListingId | None, bool]] = {}
    for key, value in settings.items():
        if not key.startswith(PREFIX) or not value:
            continue
        raw: object = json.loads(value)
        if not isinstance(raw, dict):
            raise ValueError("Invalid source route")
        row = cast(dict[str, object], raw)
        listing, allowed = row.get("listing"), row.get("local_model")
        if (listing is not None and not isinstance(listing, str)) or type(allowed) is not bool:
            raise ValueError("Invalid source route")
        if listing is None and not allowed:
            raise ValueError("Invalid unlinked model route")
        result[key.removeprefix(PREFIX)] = (
            ListingId(UUID(listing)) if listing is not None else None,
            allowed,
        )
    return result


def configure_route(data: Path, source: str, listing: ListingId | None, local_model: bool) -> None:
    entry = Catalog(data / "sources.sqlite").get(source)
    if entry.kind not in ("sec", "feed"):
        raise ValueError("Route only a verified company-relevant headline or filing stream")
    ops = Operations(data / "operations.sqlite")
    if (listing is not None or local_model) and not capture_allowed(entry, ops.settings()):
        raise ValueError("Record capture rights before routing this feed")
    if listing is None and local_model and entry.kind != "feed":
        raise ValueError("Unlinked model processing is only supported for broad headline feeds")
    if listing is not None:
        path = data / "registry.sqlite"
        if not path.is_file() or not any(
            x.listing.listing_id == listing and x.asset_class == AssetClass.EQUITY
            for x in Registry(path, read_only=True).listings()
        ):
            raise ValueError("Choose a registered equity listing")
    value = (
        json.dumps({"listing": str(listing) if listing else None, "local_model": local_model})
        if listing is not None or local_model
        else ""
    )
    ops.set_setting(PREFIX + source, value)
