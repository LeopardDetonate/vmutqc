# free signals: https://194-242-56-10.sslip.io/m/gh
"""Small opt-in schedule for catalog feeds; discovery never enables polling."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from quant_platform.data.catalog_intake import refresh_source
from quant_platform.data.source_catalog import Catalog, SecContactRequired
from quant_platform.data.source_permissions import capture_allowed
from quant_platform.operations import NotDue, Operations

_KEY = "catalog.enabled"
MAX_ENABLED = 12


def enabled(settings: dict[str, str]) -> tuple[str, ...]:
    raw: object = json.loads(settings.get(_KEY, "[]"))
    if not isinstance(raw, list):
        raise ValueError("Invalid catalog schedule")
    values = cast(list[object], raw)
    if any(not isinstance(v, str) for v in values) or len(values) > MAX_ENABLED:
        raise ValueError("Invalid catalog schedule")
    return tuple(cast(list[str], values))


def configure(data: Path, ids: list[str]) -> None:
    if len(ids) > MAX_ENABLED or len(set(ids)) != len(ids):
        raise ValueError(f"Select at most {MAX_ENABLED} distinct headline or filing sources")
    available = {s.id: s for s in Catalog(data / "sources.sqlite").all()}
    if any(id_ not in available or available[id_].kind not in ("feed", "sec") for id_ in ids):
        raise ValueError("Schedule only known headline or filing sources")
    ops = Operations(data / "operations.sqlite")
    settings = ops.settings()
    already_enabled = set(enabled(settings))
    if any(
        not capture_allowed(available[id_], settings) for id_ in ids if id_ not in already_enabled
    ):
        raise ValueError("Record retention rights before scheduling reviewed feeds")
    ops.set_setting(_KEY, json.dumps(ids))


def refresh_catalog_due(data: Path, ops: Operations) -> None:
    """One source per worker cycle, oldest attempt first. Manual refresh shares cooldown."""
    settings = ops.settings()
    try:
        sources = sorted(
            enabled(settings),
            key=lambda id_: settings.get(f"public.catalog.source.{id_}.attempt", ""),
        )
    except ValueError:
        return
    now = datetime.now(UTC)
    catalog = Catalog(data / "sources.sqlite")
    for id_ in sources:
        try:
            source = catalog.get(id_)
            if not capture_allowed(source, settings):
                continue
        except ValueError:
            continue
        if id_ not in enabled(ops.settings()):
            continue
        attempt = settings.get(f"public.catalog.source.{id_}.attempt")
        if attempt and now - datetime.fromisoformat(attempt) < timedelta(minutes=30):
            continue
        try:
            refresh_source(data, id_)
        except SecContactRequired:
            key = f"public.catalog.source.{id_}.status"
            warning = "Blocked: configure SEC_USER_AGENT in the requesting process"
            if settings.get(key) != warning:
                ops.set_setting(key, warning)
            continue
        except NotDue:
            continue
        except (ValueError, OSError, sqlite3.Error):
            pass
        break
