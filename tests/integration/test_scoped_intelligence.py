"""Rights, provenance and broad-feed drafts are explicit."""

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from quant_platform.data.catalog_intake import parse_headlines
from quant_platform.data.catalog_jobs import configure
from quant_platform.data.company_aliases import CandidateMatcher
from quant_platform.data.source_catalog import seeds
from quant_platform.data.source_permissions import capture_allowed, set_capture_permission
from quant_platform.data.source_routes import configure_route
from quant_platform.domain.instruments import InstrumentId
from quant_platform.information import InformationStore
from quant_platform.local_intelligence import (
    Ollama,
    configure_model,
    interpret_due,
    parse_interpretation,
    unlinked_suggestions,
)
from quant_platform.operations import Operations

HEADLINE = "Central bank expects inflation to reach 2% next year"
MENTION = {
    "scope": "global",
    "factor": "inflation",
    "kind": "forecast",
    "timing": "future",
    "entity_text": "inflation",
    "speaker_text": "Central bank",
    "time_text": "next year",
    "value_text": "2%",
    "quote": HEADLINE,
}


def test_rights_gated_capture_and_schedule(tmp_path: Path) -> None:
    source = next(s for s in seeds() if s.provider == "ars")
    ops = Operations(tmp_path / "operations.sqlite")
    assert not capture_allowed(source, ops.settings())
    with pytest.raises(ValueError):
        configure(tmp_path, [source.id])
    set_capture_permission(tmp_path, source.id, "synthetic test permission")
    configure(tmp_path, [source.id])
    configure_route(tmp_path, source.id, None, True)
    assert capture_allowed(source, ops.settings())
    set_capture_permission(tmp_path, source.id, "")
    assert not capture_allowed(source, ops.settings())
    configure(tmp_path, [])


def test_broad_draft_with_quote_and_time_validation(tmp_path: Path) -> None:
    source = next(s for s in seeds() if s.provider == "ftc")
    configure_route(tmp_path, source.id, None, True)
    configure_model(tmp_path, "local:tag")
    now = datetime.now(UTC)
    raw = (
        f"<rss><channel><item><title>{HEADLINE}</title><link>https://example.org/a</link>"
        '<dc:creator xmlns:dc="http://purl.org/dc/elements/1.1/">Reporter Name'
        "</dc:creator></item></channel></rss>"
    ).encode()
    rows, _ = parse_headlines(source, raw, now)
    assert rows[0].reported_byline == "Reporter Name"
    path = tmp_path / "information.sqlite"
    InformationStore(path).append(rows, catalog_source=source.id)

    class Fake(Ollama):
        def digest(self, name: str) -> str:
            return "a" * 64

        def interpret(self, name: str, headline: str, symbol: str, factors: dict[str, str]) -> str:
            assert symbol == "unresolved" and headline == HEADLINE
            return json.dumps({"hints": [], "mentions": [MENTION]})

    interpret_due(tmp_path, Operations(tmp_path / "operations.sqlite"), Fake())
    drafts = unlinked_suggestions(path, datetime.now(UTC))
    assert len(drafts) == 1 and drafts[0]["mentions"] == [MENTION]
    for bad in ({"value_text": "3%"}, {"factor": "management_quality"}):
        with pytest.raises(ValueError):
            parse_interpretation(
                json.dumps({"hints": [], "mentions": [MENTION | bad]}),
                HEADLINE,
                {},
                scoped_only=True,
            )


def test_exact_alias_candidates_are_not_substrings() -> None:
    instrument = InstrumentId(uuid4())
    matcher = CandidateMatcher({instrument: ("example corp", "$abc")}, (instrument,))
    assert matcher.match("EXAMPLE Corp and $ABC gain") == {
        str(instrument): ["example corp", "$abc"]
    }
    assert matcher.match("ABC and example corporation") == {}
