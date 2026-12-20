# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Bounded, unambiguous JSON inputs for offline return research."""

import json
from pathlib import Path
from typing import Never

from quant_platform.local_inputs import read_regular_file


def _reject_constant(_: str) -> Never:
    raise ValueError("Invalid research JSON constant")


def read_research_json(path: Path, *, max_bytes: int, input_name: str) -> tuple[bytes, object]:
    """Read one regular file and check JSON syntax before schema validation."""
    raw = read_regular_file(path, max_bytes=max_bytes)
    return raw, parse_research_json(raw, input_name=input_name)


def parse_research_json(raw: bytes, *, input_name: str) -> object:
    """Check already bounded research evidence for ambiguous JSON syntax."""

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError(f"Duplicate {input_name} JSON key")
        return result

    try:
        parsed: object = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=_reject_constant,
        )
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        raise ValueError("Invalid research JSON") from None
    return parsed
