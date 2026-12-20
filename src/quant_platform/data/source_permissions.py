# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Operator-confirmed rights gates for new commercial headline streams."""

from pathlib import Path

from quant_platform.data.expanded_feeds import REVIEW_REQUIRED
from quant_platform.data.source_catalog import Catalog, Source
from quant_platform.operations import Operations

PREFIX = "catalog.capture_permission."


def capture_allowed(source: Source, settings: dict[str, str]) -> bool:
    return source.provider not in REVIEW_REQUIRED or bool(settings.get(PREFIX + source.id))


def set_capture_permission(data: Path, id_: str, note: str) -> None:
    source = Catalog(data / "sources.sqlite").get(id_)
    if source.provider not in REVIEW_REQUIRED:
        raise ValueError("This source does not use the commercial feed review gate")
    if len(note) > 500:
        raise ValueError("Rights reference must be at most 500 characters")
    # A nonempty reference is an operator attestation, not a licence verification.
    # Empty text revokes future capture. Existing evidence is not deleted.
    Operations(data / "operations.sqlite").set_setting(PREFIX + source.id, note.strip())
