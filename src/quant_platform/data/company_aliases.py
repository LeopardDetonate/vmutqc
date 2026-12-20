"""Explicit aliases generate candidates only; they never create listing associations."""

import json
import re
import unicodedata
from collections.abc import Iterable
from pathlib import Path
from typing import cast
from uuid import UUID

from quant_platform.data.registry import Registry
from quant_platform.domain.instruments import AssetClass, InstrumentId
from quant_platform.operations import Operations

PREFIX = "intelligence.company_aliases."


def _normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def aliases(settings: dict[str, str]) -> dict[InstrumentId, tuple[str, ...]]:
    result: dict[InstrumentId, tuple[str, ...]] = {}
    for key, value in settings.items():
        if not key.startswith(PREFIX) or not value:
            continue
        raw: object = json.loads(value)
        if not isinstance(raw, list):
            raise ValueError("Invalid company aliases")
        entries = cast(list[object], raw)
        if any(not isinstance(x, str) for x in entries):
            raise ValueError("Invalid company aliases")
        result[InstrumentId(UUID(key.removeprefix(PREFIX)))] = tuple(cast(list[str], entries))
    return result


def configure_aliases(data: Path, instrument: InstrumentId, names: list[str]) -> None:
    path = data / "registry.sqlite"
    if not path.is_file() or not any(
        row.listing.instrument_id == instrument and row.asset_class == AssetClass.EQUITY
        for row in Registry(path, read_only=True).listings()
    ):
        raise ValueError("Choose a registered equity instrument")
    clean = tuple(_normalized(name) for name in names)
    if (
        len(clean) > 15
        or len(set(clean)) != len(clean)
        or any(
            not 1 <= len(name) <= 100
            or not any(c.isalnum() for c in name)
            or (len(name) < 4 and not re.fullmatch(r"\$[a-z][a-z0-9]{1,9}", name))
            for name in clean
        )
    ):
        raise ValueError("Use at most 15 distinct names of four characters or explicit cashtags")
    ops = Operations(data / "operations.sqlite")
    other = {
        name for id_, rows in aliases(ops.settings()).items() if id_ != instrument for name in rows
    }
    if any(name in other for name in clean):
        raise ValueError("Alias already configured for another instrument; disambiguate it")
    ops.set_setting(PREFIX + str(instrument), json.dumps(clean) if clean else "")


class CandidateMatcher:
    """Compile once per batch; only first-capture candidates are retained."""

    def __init__(
        self, configured: dict[InstrumentId, tuple[str, ...]], valid: Iterable[InstrumentId]
    ) -> None:
        valid_ids = set(valid)
        self.patterns: list[tuple[InstrumentId, str, re.Pattern[str]]] = []
        for instrument, names in configured.items():
            if instrument not in valid_ids:
                continue
            for name in names:
                self.patterns.append(
                    (instrument, name, re.compile(r"(?<!\w)" + re.escape(name) + r"(?!\w)"))
                )

    def match(self, title: str) -> dict[str, list[str]]:
        text = _normalized(title)
        matches: dict[str, list[str]] = {}
        for instrument, name, pattern in self.patterns:
            if pattern.search(text):
                matches.setdefault(str(instrument), []).append(name)
        return matches
